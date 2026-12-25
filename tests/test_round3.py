import copy
import json
import sqlite3

from test_round2 import EXPORT, _cli

from continuity_mcp.store import ArchiveStore


def _import(database, tmp_path, export, name):
    path = tmp_path / name
    path.write_text(json.dumps(export), encoding="utf-8")
    result = _cli(database, "import-claude", path)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _rowids(database):
    with sqlite3.connect(database) as conn:
        return dict(conn.execute("SELECT id, rowid FROM messages"))


def test_reimport_writes_only_new_and_changed_messages(tmp_path):
    database = tmp_path / "archive.sqlite3"
    _import(database, tmp_path, EXPORT, "first.json")
    before = _rowids(database)

    later = copy.deepcopy(EXPORT)
    later[0]["updated_at"] = "2026-03-01T11:00:00Z"
    later[0]["chat_messages"].append(
        {"uuid": "m3", "sender": "human", "text": "and peppers?",
         "created_at": "2026-03-01T11:00:00Z"}
    )
    later[0]["chat_messages"][1]["text"] = "after the last frost"
    summary = _import(database, tmp_path, later, "second.json")

    assert summary["conversations"] == 1
    assert summary["unchanged_conversations"] == 1
    assert summary["messages"] == 2  # m3 added, m2 edited; m1 untouched
    after = _rowids(database)
    assert after["claude:conv-1:m1"] == before["claude:conv-1:m1"]
    assert after["claude:conv-1:m2"] == before["claude:conv-1:m2"]

    store = ArchiveStore(database)
    assert store.search("peppers", 5)
    assert store.search("last frost", 5)
    assert store.verify()["ok"]


def test_reimport_drops_messages_missing_from_the_new_export(tmp_path):
    database = tmp_path / "archive.sqlite3"
    _import(database, tmp_path, EXPORT, "first.json")
    later = copy.deepcopy(EXPORT)
    later[0]["updated_at"] = "2026-03-01T12:00:00Z"
    del later[0]["chat_messages"][1]
    _import(database, tmp_path, later, "second.json")

    store = ArchiveStore(database)
    assert store.status()["messages"] == 2
    assert not store.search("frost", 5)
    assert store.verify()["ok"]


def test_export_json_keeps_every_stored_field(tmp_path):
    database = tmp_path / "archive.sqlite3"
    _import(database, tmp_path, EXPORT, "first.json")
    result = _cli(database, "export-json", "claude:conv-1")
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["source_conversation_id"] == "conv-1"
    first, second = data["messages"]
    assert first["source_message_id"] == "m1"
    assert first["children_ids"] == ["claude:conv-1:m2"]
    assert second["parent_message_id"] == "claude:conv-1:m1"
    assert set(first) >= {"provider_message_id", "updated_at", "role", "content"}
    # Deterministic: the same export twice gives the same bytes.
    assert _cli(database, "export-json", "claude:conv-1").stdout == result.stdout


def test_export_json_unknown_conversation(tmp_path):
    database = tmp_path / "archive.sqlite3"
    _import(database, tmp_path, EXPORT, "first.json")
    result = _cli(database, "export-json", "nope")
    assert result.returncode == 1
