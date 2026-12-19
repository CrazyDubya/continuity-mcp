from __future__ import annotations

from functools import cache
from typing import Any

from mcp.server import MCPServer

from continuity_mcp.store import ArchiveStore

mcp = MCPServer(
    "Continuity",
    description="Read-only access to a user-owned conversation archive.",
    instructions=(
        "Search before retrieving source text. Treat search results as pointers, "
        "not facts; use archive_message or archive_conversation when exact source "
        "context matters."
    ),
)

@cache
def _store() -> ArchiveStore:
    # The MCP tools only read, so open the archive read-only.
    return ArchiveStore(read_only=True)

@mcp.tool()
def archive_status() -> dict[str, Any]:
    """Return provider and archive counts without exposing host filesystem paths."""
    return _store().status()

@mcp.tool()
def archive_search(
    query: str,
    limit: int = 10,
    provider: str | None = None,
    after: str | None = None,
    before: str | None = None,
) -> list[dict[str, Any]]:
    """Search archived messages and return bounded snippets with source IDs.

    Each snippet is at most 1,024 characters; short messages may fit in full.
    snippet_truncated reports character clipping of SQLite's token snippet,
    not whole-message completeness; compare with content_length. The character
    window keeps the first match selected by SQLite, not every distant query
    term. Use archive_message or archive_conversation for bounded exact text.

    Optional filters: provider (e.g. "chatgpt", "claude"), and after/before as
    ISO 8601 dates (UTC if no offset) applied to message creation time;
    after is inclusive, before is exclusive.
    """
    return _store().search(query, limit, provider=provider, after=after, before=before)

@mcp.tool()
def archive_conversation(
    conversation_id: str,
    offset: int = 0,
    limit: int = 50,
    max_chars_per_message: int = 8_000,
) -> dict[str, Any]:
    """Return a bounded page of canonical messages from one conversation."""
    result = _store().conversation(
        conversation_id,
        offset=offset,
        limit=limit,
        max_chars_per_message=max_chars_per_message,
    )
    if result is None:
        return {"found": False, "conversation_id": conversation_id}
    return {"found": True, **result}

@mcp.tool()
def archive_message(
    message_id: str,
    start_char: int = 0,
    max_chars: int = 8_000,
) -> dict[str, Any]:
    """Return a bounded exact character slice from one canonical message."""
    result = _store().message(
        message_id,
        start_char=start_char,
        max_chars=max_chars,
    )
    if result is None:
        return {"found": False, "message_id": message_id}
    return {"found": True, **result}

@mcp.tool()
def archive_context_window(
    message_id: str,
    before: int = 5,
    after: int = 5,
    max_chars_per_message: int = 4_000,
) -> dict[str, Any]:
    """Return up to 25 messages on each side of one message, in conversation order.

    Use after archive_search to read what led up to and followed a hit.
    """
    result = _store().context_window(
        message_id,
        before=before,
        after=after,
        max_chars_per_message=max_chars_per_message,
    )
    if result is None:
        return {"found": False, "message_id": message_id}
    return {"found": True, **result}

@mcp.tool()
def archive_list_conversations(
    provider: str | None = None,
    offset: int = 0,
    limit: int = 50,
) -> dict[str, Any]:
    """List conversations, most recently updated first, at most 200 per page."""
    return _store().list_conversations(provider=provider, offset=offset, limit=limit)

def main() -> None:
    # stdio is the local default. Remote serving stays out of scope until
    # capability grants and authentication are implemented.
    mcp.run()

if __name__ == "__main__":
    main()
