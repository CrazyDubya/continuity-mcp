from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from platformdirs import user_data_path

from continuity_mcp.models import CanonicalConversation

_SEARCH_LIMIT_MAX = 50
_SEARCH_SNIPPET_CHARS_MAX = 1_024
_CONVERSATION_LIMIT_MAX = 200
_MESSAGE_CHARS_MAX = 20_000
_CONTEXT_WINDOW_MAX = 25
_LIST_LIMIT_MAX = 200

@dataclass(frozen=True, slots=True)
class SourceRecord:
    id: int
    sha256: str
    size_bytes: int
    path: Path

def default_db_path() -> Path:
    configured = os.environ.get("CONTINUITY_DB")
    if configured:
        return Path(configured).expanduser()
    return user_data_path("continuity-mcp", appauthor=False) / "continuity.sqlite3"

def _id_component(value: str) -> str:
    return quote(value, safe="")


def _canonical_conversation_id(provider: str, source_id: str) -> str:
    return f"{_id_component(provider)}:{_id_component(source_id)}"


def _canonical_message_id(provider: str, conversation_id: str, source_id: str) -> str:
    return (
        f"{_id_component(provider)}:{_id_component(conversation_id)}:"
        f"{_id_component(source_id)}"
    )

def _validate_conversation(
    conversation: CanonicalConversation,
    source_provider: str,
) -> None:
    if not conversation.provider:
        raise ValueError("Conversation provider must not be empty")
    if conversation.provider != source_provider:
        raise ValueError("Imported conversation provider does not match source provider")
    if not conversation.conversation_id:
        raise ValueError("Conversation id must not be empty")

    messages_by_id = {}
    for message in conversation.messages:
        if message.provider != conversation.provider:
            raise ValueError(
                "Message provider does not match its conversation provider"
            )
        if message.conversation_id != conversation.conversation_id:
            raise ValueError(
                "Message conversation id does not match its conversation"
            )
        if not message.message_id:
            raise ValueError("Message id must not be empty")
        if message.message_id in messages_by_id:
            raise ValueError(f"Duplicate message id: {message.message_id}")
        messages_by_id[message.message_id] = message

    for message in conversation.messages:
        if message.parent_id is not None:
            parent = messages_by_id.get(message.parent_id)
            if parent is None:
                raise ValueError(
                    f"Unknown parent message id {message.parent_id!r} "
                    f"for {message.message_id!r}"
                )
            if message.message_id not in parent.children_ids:
                raise ValueError(
                    f"Parent/child mismatch for {message.message_id!r}"
                )

        for child_id in message.children_ids:
            child = messages_by_id.get(child_id)
            if child is None:
                raise ValueError(
                    f"Unknown child message id {child_id!r} "
                    f"for {message.message_id!r}"
                )
            if child.parent_id != message.message_id:
                raise ValueError(
                    f"Parent/child mismatch for {child_id!r}"
                )


def _conversation_fingerprint(conversation: CanonicalConversation) -> str:
    payload = {
        "provider": conversation.provider,
        "conversation_id": conversation.conversation_id,
        "title": conversation.title,
        "created_at": conversation.created_at,
        "updated_at": conversation.updated_at,
        "messages": [
            {
                "message_id": message.message_id,
                "provider_message_id": message.provider_message_id,
                "role": message.role,
                "content": message.content,
                "created_at": message.created_at,
                "updated_at": message.updated_at,
                "parent_id": message.parent_id,
                "children_ids": message.children_ids,
            }
            for message in conversation.messages
        ],
    }
    serialized = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


# Message columns compared on re-import, in the order they are stored.
_MESSAGE_VALUE_COLUMNS = (
    "source_message_id, provider_message_id, role, content, "
    "created_at, updated_at, parent_message_id, children_json"
)
_MESSAGE_UPDATE_SET = ", ".join(
    f"{column.strip()} = ?" for column in _MESSAGE_VALUE_COLUMNS.split(",")
)


def _fts_query(query: str) -> str:
    # Quote normalized lexical terms so user input cannot become FTS operators
    # while retaining precise AND semantics for baseline retrieval.
    terms = re.findall(r"[\w'-]+", query, flags=re.UNICODE)
    if not terms:
        raise ValueError("Search query must contain at least one searchable term")
    return " ".join(f'"{term}"' for term in terms)

def _parse_time_bound(value: str | float | None, name: str) -> float | None:
    """Accept an epoch number or an ISO 8601 date/datetime; naive values are UTC."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    try:
        return float(text)
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as error:
        raise ValueError(
            f"{name} must be an ISO 8601 date such as 2026-01-31 or an epoch number"
        ) from error
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


class ArchiveStore:
    def __init__(self, path: str | Path | None = None, *, read_only: bool = False):
        self.path = Path(path).expanduser() if path else default_db_path()
        self.sources_dir = self.path.parent / "sources"
        # Read-only stores (the MCP server) open an existing archive with
        # mode=ro + query_only so SQLite itself refuses writes. A missing
        # archive is still created once, so a fresh server has a schema to read.
        self.read_only = False
        if read_only and self.path.exists():
            self.read_only = True
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)

        if os.name != "nt":
            fd = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)
            os.close(fd)
            self.path.chmod(0o600)

        self._initialize()

        if os.name != "nt" and self.sources_dir.exists():
            self.sources_dir.chmod(0o700)
        self.read_only = read_only

    def _connect(self) -> sqlite3.Connection:
        if self.read_only:
            uri = self.path.resolve().as_uri() + "?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        else:
            conn = sqlite3.connect(self.path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        if self.read_only:
            conn.execute("PRAGMA query_only = ON")
            conn.execute("PRAGMA temp_store = MEMORY")
        return conn

    def _initialize(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sources (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    provider TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    original_name TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(provider, sha256)
                );

                CREATE TABLE IF NOT EXISTS imports (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_id INTEGER NOT NULL REFERENCES sources(id),
                    imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );

                CREATE INDEX IF NOT EXISTS idx_imports_source
                    ON imports(source_id);

                CREATE TABLE IF NOT EXISTS conversations (
                    id TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    source_conversation_id TEXT NOT NULL,
                    source_id INTEGER NOT NULL REFERENCES sources(id),
                    canonical_sha256 TEXT NOT NULL,
                    title TEXT NOT NULL,
                    created_at REAL,
                    updated_at REAL,
                    UNIQUE(provider, source_conversation_id)
                );

                CREATE TABLE IF NOT EXISTS messages (
                    id TEXT PRIMARY KEY,
                    conversation_id TEXT NOT NULL
                        REFERENCES conversations(id) ON DELETE CASCADE,
                    source_message_id TEXT NOT NULL,
                    provider_message_id TEXT,
                    role TEXT,
                    content TEXT NOT NULL,
                    created_at REAL,
                    updated_at REAL,
                    parent_message_id TEXT,
                    children_json TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_messages_conversation
                    ON messages(conversation_id);
                CREATE INDEX IF NOT EXISTS idx_messages_conv_order
                    ON messages(conversation_id, created_at, id);
                CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
                    content,
                    content='messages',
                    content_rowid='rowid',
                    tokenize='unicode61'
                );

                CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
                    INSERT INTO messages_fts(rowid, content)
                    VALUES (new.rowid, new.content);
                END;

                CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
                    INSERT INTO messages_fts(messages_fts, rowid, content)
                    VALUES ('delete', old.rowid, old.content);
                END;

                CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE ON messages BEGIN
                    INSERT INTO messages_fts(messages_fts, rowid, content)
                    VALUES ('delete', old.rowid, old.content);
                    INSERT INTO messages_fts(rowid, content)
                    VALUES (new.rowid, new.content);
                END;
                """
            )

    def ingest_source(self, source_path: str | Path, provider: str) -> SourceRecord:
        """Copy exact source bytes into content-addressed local storage."""
        if not provider or not provider.strip():
            raise ValueError("Provider must not be empty")

        source = Path(source_path).expanduser().resolve()
        if not source.is_file():
            raise FileNotFoundError(source)

        self.sources_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        if os.name != "nt":
            self.sources_dir.chmod(0o700)

        digest = hashlib.sha256()
        size_bytes = 0

        fd, temporary_name = tempfile.mkstemp(
            prefix=".ingest-", dir=self.sources_dir
        )
        temporary = Path(temporary_name)

        try:
            with source.open("rb") as input_file, os.fdopen(fd, "wb") as output_file:
                for block in iter(lambda: input_file.read(1024 * 1024), b""):
                    digest.update(block)
                    size_bytes += len(block)
                    output_file.write(block)
                output_file.flush()
                os.fsync(output_file.fileno())

            sha256 = digest.hexdigest()
            stored = self.sources_dir / f"{sha256}.blob"
            # The temporary file is already the exact, freshly hashed source.
            # Replacing the content-addressed target repairs any local corruption
            # without another copy of the source bytes.
            os.replace(temporary, stored)
            if os.name != "nt":
                stored.chmod(0o600)
        except BaseException:
            if temporary.exists():
                temporary.unlink()
            raise

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO sources(provider, sha256, original_name, size_bytes)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(provider, sha256) DO NOTHING
                """,
                (provider, sha256, source.name, size_bytes),
            )
            row = conn.execute(
                """
                SELECT id, sha256, size_bytes
                FROM sources
                WHERE provider = ? AND sha256 = ?
                """,
                (provider, sha256),
            ).fetchone()

        if row is None:
            raise RuntimeError("Failed to persist source metadata")

        return SourceRecord(
            id=row["id"],
            sha256=row["sha256"],
            size_bytes=row["size_bytes"],
            path=self.sources_dir / f"{row['sha256']}.blob",
        )

    def import_conversations(
        self,
        conversations: Iterable[CanonicalConversation],
        *,
        source_id: int,
        force_reimport: bool = False,
    ) -> dict[str, int | bool]:
        imported_conversations = 0
        imported_messages = 0
        unchanged_conversations = 0

        with self._connect() as conn:
            source_row = conn.execute(
                "SELECT provider FROM sources WHERE id = ?", (source_id,)
            ).fetchone()
            if source_row is None:
                raise ValueError(f"Unknown source id: {source_id}")
            source_provider = source_row["provider"]

            already_imported = conn.execute(
                "SELECT 1 FROM imports WHERE source_id = ? LIMIT 1",
                (source_id,),
            ).fetchone()
            if already_imported is not None and not force_reimport:
                return {
                    "conversations": 0,
                    "messages": 0,
                    "unchanged_conversations": 0,
                    "duplicate_source": True,
                }

            for conversation in conversations:
                _validate_conversation(conversation, source_provider)

                canonical_conversation_id = _canonical_conversation_id(
                    conversation.provider, conversation.conversation_id
                )
                canonical_sha256 = _conversation_fingerprint(conversation)

                existing = conn.execute(
                    "SELECT canonical_sha256 FROM conversations WHERE id = ?",
                    (canonical_conversation_id,),
                ).fetchone()
                if (
                    existing is not None
                    and existing["canonical_sha256"] == canonical_sha256
                    and not force_reimport
                ):
                    unchanged_conversations += 1
                    continue

                existing_messages: dict[str, tuple[Any, ...]] = {}
                if force_reimport:
                    # --force rebuilds every canonical row from scratch.
                    conn.execute(
                        "DELETE FROM messages WHERE conversation_id = ?",
                        (canonical_conversation_id,),
                    )
                elif existing is not None:
                    existing_messages = {
                        row[0]: tuple(row[1:])
                        for row in conn.execute(
                            f"SELECT id, {_MESSAGE_VALUE_COLUMNS} FROM messages"
                            " WHERE conversation_id = ?",
                            (canonical_conversation_id,),
                        )
                    }
                conn.execute(
                    """
                    INSERT INTO conversations(
                        id, provider, source_conversation_id, source_id,
                        canonical_sha256, title, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        source_id=excluded.source_id,
                        canonical_sha256=excluded.canonical_sha256,
                        title=excluded.title,
                        created_at=excluded.created_at,
                        updated_at=excluded.updated_at
                    """,
                    (
                        canonical_conversation_id,
                        conversation.provider,
                        conversation.conversation_id,
                        source_id,
                        canonical_sha256,
                        conversation.title,
                        conversation.created_at,
                        conversation.updated_at,
                    ),
                )

                rows = []
                for message in conversation.messages:
                    canonical_message_id = _canonical_message_id(
                        message.provider, message.conversation_id, message.message_id
                    )
                    parent_message_id = (
                        _canonical_message_id(
                            message.provider, message.conversation_id, message.parent_id
                        )
                        if message.parent_id
                        else None
                    )
                    children_ids = [
                        _canonical_message_id(
                            message.provider, message.conversation_id, child_id
                        )
                        for child_id in message.children_ids
                    ]
                    rows.append(
                        (
                            canonical_message_id,
                            canonical_conversation_id,
                            message.message_id,
                            message.provider_message_id,
                            message.role,
                            message.content,
                            message.created_at,
                            message.updated_at,
                            parent_message_id,
                            json.dumps(children_ids, separators=(",", ":")),
                        )
                    )
                # A changed conversation is usually an old thread with a few new
                # messages. Only write rows that are new or differ, and drop rows
                # that are gone, so unchanged history doesn't churn the FTS index.
                new_ids = {row[0] for row in rows}
                stale_ids = [mid for mid in existing_messages if mid not in new_ids]
                if stale_ids:
                    conn.executemany(
                        "DELETE FROM messages WHERE id = ?",
                        [(mid,) for mid in stale_ids],
                    )
                inserts = [row for row in rows if row[0] not in existing_messages]
                updates = [
                    row[2:] + (row[0],)
                    for row in rows
                    if row[0] in existing_messages
                    and existing_messages[row[0]] != tuple(row[2:])
                ]
                if updates:
                    conn.executemany(
                        f"UPDATE messages SET {_MESSAGE_UPDATE_SET} WHERE id = ?",
                        updates,
                    )
                conn.executemany(
                    """
                    INSERT INTO messages(
                        id, conversation_id, source_message_id,
                        provider_message_id, role, content,
                        created_at, updated_at, parent_message_id, children_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    inserts,
                )
                imported_messages += len(inserts) + len(updates)

                imported_conversations += 1

            conn.execute(
                "INSERT INTO imports(source_id) VALUES (?)",
                (source_id,),
            )
            if imported_conversations:
                # Refresh planner statistics after the archive actually changed.
                conn.execute("PRAGMA optimize")

        return {
            "conversations": imported_conversations,
            "messages": imported_messages,
            "unchanged_conversations": unchanged_conversations,
            "duplicate_source": False,
        }

    def status(self) -> dict[str, Any]:
        with self._connect() as conn:
            providers = {
                row["provider"]: row["count"]
                for row in conn.execute(
                    """
                    SELECT provider, COUNT(*) AS count
                    FROM conversations
                    GROUP BY provider
                    """
                )
            }
            conversation_count = conn.execute(
                "SELECT COUNT(*) FROM conversations"
            ).fetchone()[0]
            message_count = conn.execute(
                "SELECT COUNT(*) FROM messages"
            ).fetchone()[0]
            source_count = conn.execute(
                "SELECT COUNT(*) FROM sources"
            ).fetchone()[0]
            import_count = conn.execute(
                "SELECT COUNT(*) FROM imports"
            ).fetchone()[0]

        return {
            "providers": providers,
            "conversations": conversation_count,
            "messages": message_count,
            "sources": source_count,
            "imports": import_count,
        }

    def search(
        self,
        query: str,
        limit: int = 10,
        *,
        provider: str | None = None,
        after: str | float | None = None,
        before: str | float | None = None,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), _SEARCH_LIMIT_MAX))
        match_query = _fts_query(query)
        after_ts = _parse_time_bound(after, "after")
        before_ts = _parse_time_bound(before, "before")

        filters = []
        filter_params: list[Any] = []
        if provider:
            filters.append("c.provider = ?")
            filter_params.append(provider)
        if after_ts is not None:
            filters.append("m.created_at >= ?")
            filter_params.append(after_ts)
        if before_ts is not None:
            filters.append("m.created_at < ?")
            filter_params.append(before_ts)
        filter_sql = "".join(f" AND {clause}" for clause in filters)
        filter_join = (
            " JOIN messages m ON m.rowid = messages_fts.rowid"
            " JOIN conversations c ON c.id = m.conversation_id"
            if filters
            else ""
        )

        # Two phases: rank and pick the top rows first, then build snippets
        # only for those rows instead of for every match.
        # Mark matches only with delimiters absent from every returned message.
        # On collision, grow both delimiters exponentially and retry. This avoids
        # interpreting source control characters as match markup.
        before_mark, after_mark = "\x01", "\x02"
        with self._connect() as conn:
            while True:
                rows = conn.execute(
                    f"""
                    WITH top AS (
                        SELECT messages_fts.rowid AS rowid,
                               bm25(messages_fts) AS rank
                        FROM messages_fts{filter_join}
                        WHERE messages_fts MATCH ?{filter_sql}
                        ORDER BY rank
                        LIMIT ?
                    )
                    SELECT
                        m.id AS message_id,
                        m.conversation_id,
                        c.provider,
                        c.title,
                        m.role,
                        snippet(messages_fts, 0, ?, ?, ' … ', 32) AS snippet,
                        instr(m.content, ?) > 0 OR instr(m.content, ?) > 0
                            AS marker_collision,
                        length(m.content) AS content_length,
                        m.created_at,
                        s.sha256 AS source_sha256
                    FROM top
                    JOIN messages_fts ON messages_fts.rowid = top.rowid
                    JOIN messages m ON m.rowid = top.rowid
                    JOIN conversations c ON c.id = m.conversation_id
                    JOIN sources s ON s.id = c.source_id
                    WHERE messages_fts MATCH ?
                    ORDER BY top.rank, top.rowid
                    """,
                    (
                        match_query, *filter_params, limit,
                        before_mark, after_mark, before_mark, after_mark,
                        match_query,
                    ),
                ).fetchall()
                if not any(row["marker_collision"] for row in rows):
                    break
                before_mark *= 2
                after_mark *= 2
        before, after = before_mark, after_mark

        results = []
        for row in rows:
            item = dict(row)
            item.pop("marker_collision")
            marked = item["snippet"]
            first_match = marked.find(before)
            prefix = marked[:first_match] if first_match >= 0 else ""
            match_position = len(prefix.replace(before, "").replace(after, ""))
            plain = marked.replace(before, "").replace(after, "")
            start = min(
                max(0, match_position - _SEARCH_SNIPPET_CHARS_MAX // 3),
                max(0, len(plain) - _SEARCH_SNIPPET_CHARS_MAX),
            )
            item["snippet"] = plain[start:start + _SEARCH_SNIPPET_CHARS_MAX]
            item["snippet_truncated"] = len(plain) > _SEARCH_SNIPPET_CHARS_MAX
            results.append(item)
        return results

    def conversation(
        self,
        conversation_id: str,
        *,
        offset: int = 0,
        limit: int = 50,
        max_chars_per_message: int = 8_000,
    ) -> dict[str, Any] | None:
        offset = max(0, int(offset))
        limit = max(1, min(int(limit), _CONVERSATION_LIMIT_MAX))
        max_chars_per_message = max(
            256, min(int(max_chars_per_message), _MESSAGE_CHARS_MAX)
        )

        with self._connect() as conn:
            conversation = conn.execute(
                """
                SELECT
                    c.id AS conversation_id,
                    c.provider, c.source_conversation_id, c.title,
                    c.created_at, c.updated_at, s.sha256 AS source_sha256
                FROM conversations c
                JOIN sources s ON s.id = c.source_id
                WHERE c.id = ?
                """,
                (conversation_id,),
            ).fetchone()
            if conversation is None:
                return None

            message_count = conn.execute(
                "SELECT COUNT(*) FROM messages WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()[0]

            messages = conn.execute(
                """
                SELECT
                    id AS message_id,
                    source_message_id, provider_message_id, role,
                    substr(content, 1, ?) AS content,
                    length(content) AS content_length,
                    created_at, updated_at, parent_message_id, children_json
                FROM messages
                WHERE conversation_id = ?
                ORDER BY created_at IS NULL, created_at, id
                LIMIT ? OFFSET ?
                """,
                (max_chars_per_message, conversation_id, limit, offset),
            ).fetchall()

        result = dict(conversation)
        result.update(
            {
                "message_count": message_count,
                "offset": offset,
                "limit": limit,
                "has_more": offset + len(messages) < message_count,
            }
        )
        result["messages"] = []
        for row in messages:
            item = dict(row)
            children_json = item.pop("children_json")
            item["content_truncated"] = (
                item["content_length"] > max_chars_per_message
            )
            item["children_ids"] = json.loads(children_json)
            result["messages"].append(item)
        return result

    def message(
        self,
        message_id: str,
        *,
        start_char: int = 0,
        max_chars: int = 8_000,
    ) -> dict[str, Any] | None:
        start_char = max(0, int(start_char))
        max_chars = max(256, min(int(max_chars), _MESSAGE_CHARS_MAX))

        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    m.id AS message_id,
                    m.conversation_id, c.provider, c.title,
                    m.source_message_id, m.provider_message_id, m.role,
                    substr(m.content, ?, ?) AS content,
                    length(m.content) AS content_length,
                    m.created_at, m.updated_at,
                    m.parent_message_id, m.children_json,
                    s.sha256 AS source_sha256
                FROM messages m
                JOIN conversations c ON c.id = m.conversation_id
                JOIN sources s ON s.id = c.source_id
                WHERE m.id = ?
                """,
                (start_char + 1, max_chars, message_id),
            ).fetchone()

        if row is None:
            return None

        content = row["content"]
        content_length = row["content_length"]
        next_start = start_char + len(content)
        if next_start >= content_length:
            next_start = None

        result = dict(row)
        children_json = result.pop("children_json")
        result["start_char"] = start_char
        result["next_start_char"] = next_start
        result["children_ids"] = json.loads(children_json)
        return result

    def context_window(
        self,
        message_id: str,
        *,
        before: int = 5,
        after: int = 5,
        max_chars_per_message: int = 4_000,
    ) -> dict[str, Any] | None:
        """Return the messages around one message, in conversation order."""
        before = max(0, min(int(before), _CONTEXT_WINDOW_MAX))
        after = max(0, min(int(after), _CONTEXT_WINDOW_MAX))
        max_chars_per_message = max(
            256, min(int(max_chars_per_message), _MESSAGE_CHARS_MAX)
        )
        with self._connect() as conn:
            anchor = conn.execute(
                "SELECT conversation_id FROM messages WHERE id = ?", (message_id,)
            ).fetchone()
            if anchor is None:
                return None
            conversation_id = anchor["conversation_id"]
            ordered = [
                row["id"]
                for row in conn.execute(
                    """
                    SELECT id FROM messages
                    WHERE conversation_id = ?
                    ORDER BY created_at IS NULL, created_at, id
                    """,
                    (conversation_id,),
                )
            ]
            position = ordered.index(message_id)
            start = max(0, position - before)
            window_ids = ordered[start:position + after + 1]
            placeholders = ",".join("?" for _ in window_ids)
            rows = {
                row["message_id"]: row
                for row in conn.execute(
                    f"""
                    SELECT id AS message_id, role,
                           substr(content, 1, ?) AS content,
                           length(content) AS content_length,
                           created_at, parent_message_id
                    FROM messages WHERE id IN ({placeholders})
                    """,
                    (max_chars_per_message, *window_ids),
                )
            }
            title = conn.execute(
                "SELECT title FROM conversations WHERE id = ?", (conversation_id,)
            ).fetchone()["title"]

        messages = []
        for window_id in window_ids:
            item = dict(rows[window_id])
            item["content_truncated"] = item["content_length"] > max_chars_per_message
            item["is_anchor"] = window_id == message_id
            messages.append(item)
        return {
            "conversation_id": conversation_id,
            "title": title,
            "anchor_message_id": message_id,
            "anchor_position": position,
            "message_count": len(ordered),
            "has_earlier": start > 0,
            "has_later": position + after + 1 < len(ordered),
            "messages": messages,
        }

    def list_conversations(
        self,
        *,
        provider: str | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Page through conversations, most recently updated first."""
        offset = max(0, int(offset))
        limit = max(1, min(int(limit), _LIST_LIMIT_MAX))
        where = "WHERE c.provider = ?" if provider else ""
        params: list[Any] = [provider] if provider else []
        with self._connect() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) FROM conversations c {where}", params
            ).fetchone()[0]
            rows = conn.execute(
                f"""
                SELECT c.id AS conversation_id, c.provider, c.title,
                       c.created_at, c.updated_at,
                       (SELECT COUNT(*) FROM messages m
                        WHERE m.conversation_id = c.id) AS message_count
                FROM conversations c
                {where}
                ORDER BY COALESCE(c.updated_at, c.created_at) IS NULL,
                         COALESCE(c.updated_at, c.created_at) DESC, c.id
                LIMIT ? OFFSET ?
                """,
                (*params, limit, offset),
            ).fetchall()
        return {
            "total": total,
            "offset": offset,
            "limit": limit,
            "has_more": offset + len(rows) < total,
            "conversations": [dict(row) for row in rows],
        }

    def diff_import(
        self, conversations: Iterable[CanonicalConversation], provider: str
    ) -> dict[str, int]:
        """Preview an import: count what it would add or change, writing nothing."""
        new_conversations = updated_conversations = unchanged_conversations = 0
        new_messages = 0
        with self._connect() as conn:
            for conversation in conversations:
                _validate_conversation(conversation, provider)
                conversation_id = _canonical_conversation_id(
                    conversation.provider, conversation.conversation_id
                )
                existing = conn.execute(
                    "SELECT canonical_sha256 FROM conversations WHERE id = ?",
                    (conversation_id,),
                ).fetchone()
                if existing is None:
                    new_conversations += 1
                    new_messages += len(conversation.messages)
                    continue
                if existing["canonical_sha256"] == _conversation_fingerprint(conversation):
                    unchanged_conversations += 1
                    continue
                updated_conversations += 1
                known = {
                    row[0]
                    for row in conn.execute(
                        "SELECT id FROM messages WHERE conversation_id = ?",
                        (conversation_id,),
                    )
                }
                new_messages += sum(
                    1
                    for message in conversation.messages
                    if _canonical_message_id(
                        message.provider, message.conversation_id, message.message_id
                    )
                    not in known
                )
        return {
            "new_conversations": new_conversations,
            "updated_conversations": updated_conversations,
            "unchanged_conversations": unchanged_conversations,
            "new_messages": new_messages,
        }

    def stats(self) -> dict[str, Any]:
        """Per-provider counts and date ranges, plus on-disk sizes."""
        with self._connect() as conn:
            providers = {}
            for row in conn.execute(
                """
                SELECT c.provider AS provider,
                       COUNT(DISTINCT c.id) AS conversations,
                       MIN(c.updated_at) AS first_updated,
                       MAX(c.updated_at) AS last_updated
                FROM conversations c
                GROUP BY c.provider
                ORDER BY c.provider
                """
            ):
                providers[row["provider"]] = {
                    "conversations": row["conversations"],
                    "messages": 0,
                    "first_updated_at": row["first_updated"],
                    "last_updated_at": row["last_updated"],
                }
            for row in conn.execute(
                """
                SELECT c.provider AS provider, COUNT(*) AS messages
                FROM messages m JOIN conversations c ON c.id = m.conversation_id
                GROUP BY c.provider
                """
            ):
                providers.setdefault(row["provider"], {"conversations": 0})["messages"] = row["messages"]
        blob_bytes = 0
        blob_files = 0
        if self.sources_dir.is_dir():
            for blob in self.sources_dir.glob("*.blob"):
                blob_files += 1
                blob_bytes += blob.stat().st_size
        db_bytes = sum(
            candidate.stat().st_size
            for candidate in (self.path, Path(f"{self.path}-wal"))
            if candidate.exists()
        )
        return {
            "providers": providers,
            "source_files": blob_files,
            "source_bytes": blob_bytes,
            "database_bytes": db_bytes,
        }

    def verify(self) -> dict[str, Any]:
        """Check stored source bytes against their hashes and the FTS index."""
        missing: list[str] = []
        mismatched: list[str] = []
        with self._connect() as conn:
            sources = conn.execute("SELECT sha256 FROM sources ORDER BY id").fetchall()
            for row in sources:
                blob = self.sources_dir / f"{row['sha256']}.blob"
                if not blob.is_file():
                    missing.append(row["sha256"])
                    continue
                digest = hashlib.sha256()
                with blob.open("rb") as handle:
                    for block in iter(lambda: handle.read(1024 * 1024), b""):
                        digest.update(block)
                if digest.hexdigest() != row["sha256"]:
                    mismatched.append(row["sha256"])
            try:
                conn.execute(
                    "INSERT INTO messages_fts(messages_fts, rank) VALUES ('integrity-check', 1)"
                )
                fts_ok, fts_error = True, None
            except sqlite3.DatabaseError as error:
                fts_ok, fts_error = False, str(error)
        return {
            "ok": not missing and not mismatched and fts_ok,
            "sources_checked": len(sources),
            "missing_sources": missing,
            "mismatched_sources": mismatched,
            "fts_ok": fts_ok,
            "fts_error": fts_error,
        }

    def rebuild_fts(self) -> dict[str, Any]:
        """Rebuild the derived full-text index from canonical messages."""
        with self._connect() as conn:
            conn.execute("INSERT INTO messages_fts(messages_fts) VALUES ('rebuild')")
            count = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        return {"rebuilt": True, "messages_indexed": count}

    def conversation_messages(self, conversation_id: str) -> dict[str, Any] | None:
        """Full, unbounded conversation text for local CLI export (never MCP)."""
        with self._connect() as conn:
            conversation = conn.execute(
                """
                SELECT c.id AS conversation_id, c.provider,
                       c.source_conversation_id, c.title,
                       c.created_at, c.updated_at, s.sha256 AS source_sha256
                FROM conversations c JOIN sources s ON s.id = c.source_id
                WHERE c.id = ?
                """,
                (conversation_id,),
            ).fetchone()
            if conversation is None:
                return None
            messages = conn.execute(
                """
                SELECT id AS message_id, source_message_id, provider_message_id,
                       role, content, created_at, updated_at,
                       parent_message_id, children_json
                FROM messages WHERE conversation_id = ?
                ORDER BY created_at IS NULL, created_at, id
                """,
                (conversation_id,),
            ).fetchall()
        result = dict(conversation)
        result["messages"] = []
        for row in messages:
            item = dict(row)
            item["children_ids"] = json.loads(item.pop("children_json"))
            result["messages"].append(item)
        return result
