import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from continuity_mcp.models import CanonicalConversation, CanonicalMessage
from continuity_mcp.providers.chatgpt import iter_chatgpt_export
from continuity_mcp.providers.claude import iter_claude_export, parse_claude_export
from continuity_mcp.store import ArchiveStore

SRC = str(Path(__file__).resolve().parents[1] / "src")

CLAUDE_EXPORT = [
    {
        "uuid": "conv-1",
        "name": "Garden planning",
        "created_at": "2026-03-01T10:00:00Z",
        "updated_at": "2026-03-01T10:05:00Z",
        "chat_messages": [
            {
                "uuid": "m1", "sender": "human", "text": "plant tomatoes",
                "content": [{"type": "text", "text": "When should I plant tomatoes?"}],
                "created_at": "2026-03-01T10:00:00Z",
                "parent_message_uuid": "00000000-0000-4000-8000-000000000000",
                "attachments": [{"file_name": "notes.txt", "extracted_content": "zone 7b frost dates"}],
            },
            {
                "uuid": "m2", "sender": "assistant",
                "content": [{"type": "text", "text": "After the last frost."}],
                "created_at": "2026-03-01T10:01:00Z", "parent_message_uuid": "m1",
            },
            {
                "uuid": "m3", "sender": "assistant",
                "content": [{"type": "text", "text": "Retried answer about frost."}],
                "created_at": "2026-03-01T10:02:00Z", "parent_message_uuid": "m1",
            },
        ],
    },
    {
        "uuid": "conv-2", "name": "", "created_at": "2025-01-01T00:00:00Z",
        "chat_messages": [
            {"uuid": "a", "sender": "human", "text": "older linear export", "created_at": "2025-01-01T00:00:00Z"},
            {"uuid": "b", "sender": "assistant", "text": "reply", "created_at": "2025-01-01T00:00:01Z"},
        ],
    },
    {"name": "no uuid, skipped"},
]


def _cli(database, *args):
    env = os.environ.copy()
    env["PYTHONPATH"] = SRC
    return subprocess.run(
        [sys.executable, "-c", "from continuity_mcp.cli import main; main()",
         "--db", str(database), *map(str, args)],
        check=False, capture_output=True, text=True, env=env, timeout=20,
    )


def _linear(provider, conv_id, texts, start=0.0):
    ids = [f"m{i}" for i in range(len(texts))]
    return CanonicalConversation(
        provider=provider, conversation_id=conv_id, title=conv_id,
        created_at=start, updated_at=start + len(texts),
        messages=tuple(
            CanonicalMessage(
                provider=provider, conversation_id=conv_id, message_id=ids[i],
                role="user" if i % 2 == 0 else "assistant", content=text,
                created_at=start + i,
                parent_id=ids[i - 1] if i else None,
                children_ids=(ids[i + 1],) if i + 1 < len(ids) else (),
            )
            for i, text in enumerate(texts)
        ),
    )


def _store_with(tmp_path, provider, conversations):
    store = ArchiveStore(tmp_path / "a.sqlite3")
    path = tmp_path / f"{provider}.json"
    path.write_text("[]")
    source = store.ingest_source(path, provider=provider)
    store.import_conversations(conversations, source_id=source.id)
    return store


def test_claude_adapter_branches_attachments_and_linear_fallback():
    conversations = parse_claude_export(CLAUDE_EXPORT)
    assert [c.conversation_id for c in conversations] == ["conv-1", "conv-2"]
    first = conversations[0]
    by_id = {m.message_id: m for m in first.messages}
    assert by_id["m1"].parent_id is None
    assert set(by_id["m1"].children_ids) == {"m2", "m3"}
    assert by_id["m1"].role == "user"
    assert "zone 7b frost dates" in by_id["m1"].content
    assert by_id["m1"].content.startswith("When should I plant tomatoes?")
    second = conversations[1]
    assert second.title == "Untitled conversation"
    assert second.messages[1].parent_id == "a"
    assert second.messages[0].children_ids == ("b",)


def test_import_claude_cli_from_zip_then_search_filters(tmp_path):
    export = tmp_path / "claude-export.zip"
    with zipfile.ZipFile(export, "w") as archive:
        archive.writestr("conversations.json", json.dumps(CLAUDE_EXPORT))
        archive.writestr("users.json", "[]")
    database = tmp_path / "a.sqlite3"
    result = _cli(database, "import-claude", export)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["conversations"] == 2

    store = ArchiveStore(database)
    assert store.status()["providers"] == {"claude": 2}
    assert len(store.search("frost")) == 3
    assert store.search("frost", provider="chatgpt") == []
    assert len(store.search("frost", after="2026-03-01T10:01:00Z")) == 2
    assert [h["message_id"] for h in store.search("frost", before="2026-03-01T10:01:00")] == ["claude:conv-1:m1"]
    with pytest.raises(ValueError):
        store.search("frost", after="last tuesday")


def test_chatgpt_zip_import_matches_bare_json(tmp_path):
    body = json.dumps([{"id": "c1", "mapping": {"n1": {"parent": None, "children": [], "message": {
        "id": "m1", "author": {"role": "user"}, "content": {"parts": ["zipped hello"]}}}}}])
    bare = tmp_path / "conversations.json"
    bare.write_text(body)
    zipped = tmp_path / "export.zip"
    with zipfile.ZipFile(zipped, "w") as archive:
        archive.writestr("export/conversations.json", body)
    assert list(iter_chatgpt_export(zipped)) == list(iter_chatgpt_export(bare))

    empty = tmp_path / "empty.zip"
    with zipfile.ZipFile(empty, "w") as archive:
        archive.writestr("other.json", "[]")
    with pytest.raises(ValueError, match="does not contain"):
        list(iter_claude_export(empty))


def test_context_window_and_list_conversations(tmp_path):
    store = _store_with(tmp_path, "chatgpt", [
        _linear("chatgpt", "long", [f"turn {i}" for i in range(10)], start=100.0),
        _linear("chatgpt", "short", ["hi", "hello"], start=500.0),
    ])
    window = store.context_window("chatgpt:long:m5", before=2, after=1, max_chars_per_message=256)
    assert [m["message_id"] for m in window["messages"]] == [
        "chatgpt:long:m3", "chatgpt:long:m4", "chatgpt:long:m5", "chatgpt:long:m6"]
    assert window["anchor_position"] == 5
    assert window["has_earlier"] and window["has_later"]
    assert [m["is_anchor"] for m in window["messages"]] == [False, False, True, False]
    edge = store.context_window("chatgpt:long:m0", before=99, after=99)
    assert len(edge["messages"]) == 10 and not edge["has_earlier"] and not edge["has_later"]
    assert store.context_window("missing") is None

    listing = store.list_conversations(limit=1)
    assert listing["total"] == 2 and listing["has_more"]
    assert listing["conversations"][0]["conversation_id"] == "chatgpt:short"
    assert listing["conversations"][0]["message_count"] == 2
    assert store.list_conversations(provider="claude")["total"] == 0


def test_verify_detects_tampering_and_rebuild_fts(tmp_path):
    store = _store_with(tmp_path, "chatgpt", [_linear("chatgpt", "c", ["needle in text"])])
    assert store.verify()["ok"] is True
    assert store.rebuild_fts()["messages_indexed"] == 1
    assert len(store.search("needle")) == 1

    blob = next(store.sources_dir.glob("*.blob"))
    blob.write_bytes(b"tampered")
    result = _cli(store.path, "verify")
    assert result.returncode == 1
    assert json.loads(result.stdout)["mismatched_sources"]
    blob.unlink()
    assert store.verify()["missing_sources"]


def test_export_markdown(tmp_path):
    store = _store_with(tmp_path, "chatgpt", [_linear("chatgpt", "c", ["question here", "answer here"])])
    out = tmp_path / "c.md"
    result = _cli(store.path, "export-markdown", "chatgpt:c", "-o", out)
    assert result.returncode == 0, result.stderr
    text = out.read_text()
    assert text.startswith("# c\n")
    assert "## User · 1970-01-01 00:00 UTC" in text
    assert "answer here" in text
    assert _cli(store.path, "export-markdown", "nope").returncode == 1


def test_search_ranks_only_top_rows(tmp_path):
    texts = [("alpha " * (i + 1)).strip() for i in range(30)]
    store = _store_with(tmp_path, "chatgpt", [_linear("chatgpt", "c", texts)])
    hits = store.search("alpha", limit=5)
    assert len(hits) == 5
    assert len({h["message_id"] for h in hits}) == 5
