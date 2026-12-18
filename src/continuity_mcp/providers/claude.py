"""Adapter for Claude.ai data exports (conversations.json)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from itertools import chain
from pathlib import Path
from typing import Any

import ijson

from continuity_mcp.models import CanonicalConversation, CanonicalMessage
from continuity_mcp.providers.archive import open_conversations

PROVIDER = "claude"
_ROLES = {"human": "user", "assistant": "assistant"}


def _timestamp(value: Any) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def _message_text(raw: dict[str, Any]) -> str:
    """Searchable text: content blocks first, then the flat text field, then attachments."""
    parts: list[str] = []
    content = raw.get("content")
    if isinstance(content, list) and content:
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
            elif block is not None:
                parts.append(json.dumps(block, ensure_ascii=False, sort_keys=True))
    if not parts and isinstance(raw.get("text"), str):
        parts.append(raw["text"])

    for attachment in raw.get("attachments") or []:
        if not isinstance(attachment, dict):
            continue
        extracted = attachment.get("extracted_content")
        if isinstance(extracted, str) and extracted:
            name = attachment.get("file_name") or "attachment"
            parts.append(f"[attachment: {name}]\n{extracted}")
    return "\n".join(parts)


def _parse_conversation(raw: Any) -> CanonicalConversation | None:
    if not isinstance(raw, dict):
        return None
    conversation_id = raw.get("uuid")
    if conversation_id is None or conversation_id == "":
        return None
    conversation_id = str(conversation_id)

    raw_messages = [
        message for message in (raw.get("chat_messages") or [])
        if isinstance(message, dict) and message.get("uuid")
    ]
    # Keep the first occurrence of a repeated uuid so the graph stays valid.
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for message in raw_messages:
        key = str(message["uuid"])
        if key not in seen:
            seen.add(key)
            unique.append(message)

    has_parent_links = any("parent_message_uuid" in message for message in unique)
    parents: dict[str, str | None] = {}
    previous: str | None = None
    for message in unique:
        key = str(message["uuid"])
        if has_parent_links:
            parent = message.get("parent_message_uuid")
            # The export uses a fixed root sentinel; anything not in this
            # conversation is treated as no parent.
            parents[key] = str(parent) if parent is not None and str(parent) in seen and str(parent) != key else None
        else:
            # Older exports have no parent links: messages form one linear thread.
            parents[key] = previous
        previous = key

    children: dict[str, list[str]] = {str(m["uuid"]): [] for m in unique}
    for key, parent in parents.items():
        if parent is not None:
            children[parent].append(key)

    messages = [
        CanonicalMessage(
            provider=PROVIDER,
            conversation_id=conversation_id,
            message_id=str(raw_message["uuid"]),
            provider_message_id=str(raw_message["uuid"]),
            role=_ROLES.get(raw_message.get("sender"), raw_message.get("sender")),
            content=_message_text(raw_message),
            created_at=_timestamp(raw_message.get("created_at")),
            updated_at=_timestamp(raw_message.get("updated_at")),
            parent_id=parents[str(raw_message["uuid"])],
            children_ids=tuple(children[str(raw_message["uuid"])]),
        )
        for raw_message in unique
    ]
    messages.sort(
        key=lambda message: (
            message.created_at is None,
            message.created_at if message.created_at is not None else 0,
            message.message_id,
        )
    )
    return CanonicalConversation(
        provider=PROVIDER,
        conversation_id=conversation_id,
        title=str(raw.get("name") or "Untitled conversation"),
        messages=tuple(messages),
        created_at=_timestamp(raw.get("created_at")),
        updated_at=_timestamp(raw.get("updated_at")),
    )


def parse_claude_export(data: Any) -> list[CanonicalConversation]:
    """Parse an in-memory Claude conversations.json value (tests and small inputs)."""
    if not isinstance(data, list):
        raise TypeError("Claude export must be a JSON array of conversations")
    return [c for c in (_parse_conversation(raw) for raw in data) if c is not None]


def iter_claude_export(path: str | Path) -> Iterator[CanonicalConversation]:
    """Stream a Claude conversations.json (or export zip) one conversation at a time."""
    with open_conversations(Path(path)) as handle:
        events = ijson.parse(handle, use_float=True)
        first = next(events, None)
        if first is None or first[:2] != ("", "start_array"):
            raise TypeError("Claude export must be a JSON array of conversations")
        for raw in ijson.items(chain((first,), events), "item"):
            conversation = _parse_conversation(raw)
            if conversation is not None:
                yield conversation
