from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from continuity_mcp.providers.chatgpt import iter_chatgpt_export
from continuity_mcp.providers.claude import iter_claude_export
from continuity_mcp.store import ArchiveStore

_IMPORTERS = {
    "import-chatgpt": ("chatgpt", iter_chatgpt_export, "ChatGPT"),
    "import-claude": ("claude", iter_claude_export, "Claude.ai"),
}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="continuity")
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="SQLite database path",
    )
    subcommands = parser.add_subparsers(dest="command", required=True)

    for command, (_, _, label) in _IMPORTERS.items():
        importer = subcommands.add_parser(
            command,
            help=f"Import a {label} conversations.json export (or the export zip)",
        )
        importer.add_argument("path", type=Path)
        importer.add_argument(
            "--force",
            action="store_true",
            help="Rebuild canonical records even if this exact source was imported before",
        )

    diff = subcommands.add_parser(
        "diff-import",
        help="Preview what importing an export would add or change, without writing",
    )
    diff.add_argument("path", type=Path)
    diff.add_argument("--provider", choices=sorted(p for p, _, _ in _IMPORTERS.values()),
                      default="chatgpt", help="Which export format (default: chatgpt)")

    subcommands.add_parser("status", help="Show local archive status")
    subcommands.add_parser(
        "stats",
        help="Per-provider counts and date ranges, plus source and database sizes",
    )
    subcommands.add_parser(
        "verify",
        help="Check stored source files against their hashes and the search index",
    )
    subcommands.add_parser(
        "rebuild-fts",
        help="Rebuild the full-text search index from canonical messages",
    )
    export = subcommands.add_parser(
        "export-markdown",
        help="Write one conversation as Markdown",
    )
    export.add_argument("conversation_id")
    export.add_argument("-o", "--output", type=Path, default=None,
                        help="Output file (default: stdout)")
    export_json = subcommands.add_parser(
        "export-json",
        help="Write one conversation's stored records as JSON, with every field kept",
    )
    export_json.add_argument("conversation_id")
    export_json.add_argument("-o", "--output", type=Path, default=None,
                             help="Output file (default: stdout)")
    return parser


def _format_time(value: float | None) -> str:
    if value is None:
        return "unknown time"
    return datetime.fromtimestamp(value, tz=UTC).strftime("%Y-%m-%d %H:%M UTC")


def _render_markdown(conversation: dict) -> str:
    lines = [
        f"# {conversation['title']}",
        "",
        f"- Conversation: `{conversation['conversation_id']}`",
        f"- Provider: {conversation['provider']}",
        f"- Source SHA-256: `{conversation['source_sha256']}`",
        "",
    ]
    for message in conversation["messages"]:
        role = (message["role"] or "unknown").capitalize()
        lines += [
            f"## {role} · {_format_time(message['created_at'])}",
            "",
            message["content"],
            "",
        ]
    return "\n".join(lines)


def main() -> None:
    args = _build_parser().parse_args()
    store = ArchiveStore(args.db)

    if args.command in _IMPORTERS:
        provider, iterator, _ = _IMPORTERS[args.command]
        source = store.ingest_source(args.path, provider=provider)
        result = store.import_conversations(
            iterator(source.path),
            source_id=source.id,
            force_reimport=args.force,
        )
        print(
            json.dumps(
                {
                    **result,
                    "source_sha256": source.sha256,
                    "source_bytes": source.size_bytes,
                },
                indent=2,
            )
        )
        return

    if args.command == "status":
        print(json.dumps(store.status(), indent=2))
        return

    if args.command == "stats":
        print(json.dumps(store.stats(), indent=2))
        return

    if args.command == "diff-import":
        iterator = {p: it for p, it, _ in _IMPORTERS.values()}[args.provider]
        print(json.dumps(store.diff_import(iterator(args.path), args.provider), indent=2))
        return

    if args.command == "verify":
        report = store.verify()
        print(json.dumps(report, indent=2))
        if not report["ok"]:
            raise SystemExit(1)
        return

    if args.command == "rebuild-fts":
        print(json.dumps(store.rebuild_fts(), indent=2))
        return

    if args.command == "export-markdown":
        conversation = store.conversation_messages(args.conversation_id)
        if conversation is None:
            print(f"Conversation not found: {args.conversation_id}", file=sys.stderr)
            raise SystemExit(1)
        text = _render_markdown(conversation)
        if args.output is None:
            print(text)
        else:
            args.output.write_text(text, encoding="utf-8")
        return

    if args.command == "export-json":
        conversation = store.conversation_messages(args.conversation_id)
        if conversation is None:
            print(f"Conversation not found: {args.conversation_id}", file=sys.stderr)
            raise SystemExit(1)
        text = json.dumps(conversation, ensure_ascii=False, indent=2, sort_keys=True)
        if args.output is None:
            print(text)
        else:
            args.output.write_text(text + "\n", encoding="utf-8")
        return

    raise SystemExit(f"Unknown command: {args.command}")
