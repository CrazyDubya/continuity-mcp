import copy
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from continuity_mcp.store import ArchiveStore

SRC = str(Path(__file__).resolve().parents[1] / "src")

EXPORT = [
    {
        "uuid": "conv-1", "name": "Garden", "created_at": "2026-03-01T10:00:00Z",
        "updated_at": "2026-03-01T10:05:00Z",
        "chat_messages": [
            {"uuid": "m1", "sender": "human", "text": "tomatoes?", "created_at": "2026-03-01T10:00:00Z"},
            {"uuid": "m2", "sender": "assistant", "text": "after frost", "created_at": "2026-03-01T10:01:00Z"},
        ],
    },
    {
        "uuid": "conv-2", "name": "Taxes", "created_at": "2026-04-01T09:00:00Z",
        "chat_messages": [
            {"uuid": "a", "sender": "human", "text": "deadline?", "created_at": "2026-04-01T09:00:00Z"},
        ],
    },
]


def _cli(database, *args):
    env = os.environ.copy()
    env["PYTHONPATH"] = SRC
    return subprocess.run(
        [sys.executable, "-c", "from continuity_mcp.cli import main; main()",
         "--db", str(database), *map(str, args)],
        check=False, capture_output=True, text=True, env=env, timeout=20,
    )


@pytest.fixture
def imported(tmp_path):
    export = tmp_path / "conversations.json"
    export.write_text(json.dumps(EXPORT), encoding="utf-8")
    database = tmp_path / "archive.sqlite3"
    assert _cli(database, "import-claude", export).returncode == 0
    return database, export


def test_read_only_store_reads_but_refuses_writes(imported):
    database, _ = imported
    writer = ArchiveStore(database)  # an open writer, as during a CLI import
    reader = ArchiveStore(database, read_only=True)
    assert reader.read_only
    assert reader.status()["conversations"] == 2
    assert reader.search("frost", 5)
    with reader._connect() as conn, pytest.raises(sqlite3.OperationalError):
        conn.execute("DELETE FROM messages")
    assert writer.status()["messages"] == 3


def test_read_only_store_creates_missing_archive_once(tmp_path):
    database = tmp_path / "new" / "archive.sqlite3"
    store = ArchiveStore(database, read_only=True)
    assert database.exists()
    assert store.status()["conversations"] == 0


def test_server_store_is_read_only():
    from continuity_mcp import server

    source = Path(server.__file__).read_text(encoding="utf-8")
    assert "ArchiveStore(read_only=True)" in source


def test_diff_import_counts_without_writing(imported, tmp_path):
    database, _ = imported
    changed = copy.deepcopy(EXPORT)
    changed[0]["chat_messages"].append(
        {"uuid": "m3", "sender": "human", "text": "and peppers?", "created_at": "2026-03-01T10:06:00Z"}
    )
    changed.append({
        "uuid": "conv-3", "name": "New", "created_at": "2026-05-01T00:00:00Z",
        "chat_messages": [
            {"uuid": "x", "sender": "human", "text": "hi", "created_at": "2026-05-01T00:00:00Z"},
            {"uuid": "y", "sender": "assistant", "text": "hello", "created_at": "2026-05-01T00:00:01Z"},
        ],
    })
    newer = tmp_path / "newer.json"
    newer.write_text(json.dumps(changed), encoding="utf-8")

    result = _cli(database, "diff-import", newer, "--provider", "claude")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "new_conversations": 1,
        "updated_conversations": 1,
        "unchanged_conversations": 1,
        "new_messages": 3,
    }
    status = json.loads(_cli(database, "status").stdout)
    assert (status["conversations"], status["messages"], status["sources"]) == (2, 3, 1)


def test_stats_reports_providers_and_sizes(imported):
    database, _ = imported
    result = _cli(database, "stats")
    assert result.returncode == 0, result.stderr
    stats = json.loads(result.stdout)
    claude = stats["providers"]["claude"]
    assert (claude["conversations"], claude["messages"]) == (2, 3)
    assert claude["first_updated_at"] <= claude["last_updated_at"]
    assert stats["source_files"] == 1 and stats["source_bytes"] > 0
    assert stats["database_bytes"] > 0
