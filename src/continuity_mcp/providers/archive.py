"""Open a provider export whether it is the bare JSON file or the export zip."""

from __future__ import annotations

import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

CONVERSATIONS_MEMBER = "conversations.json"


@contextmanager
def open_conversations(path: str | Path) -> Iterator[BinaryIO]:
    """Yield a binary stream of conversations.json.

    A zip is read member-by-member without extracting it to disk. The member
    must be named conversations.json, at the top level or in one folder.
    """
    source = Path(path)
    if not zipfile.is_zipfile(source):
        with source.open("rb") as handle:
            yield handle
        return

    with zipfile.ZipFile(source) as archive:
        candidates = [
            info for info in archive.infolist()
            if not info.is_dir()
            and Path(info.filename).name == CONVERSATIONS_MEMBER
            and len(Path(info.filename).parts) <= 2
        ]
        if not candidates:
            raise ValueError("Export zip does not contain conversations.json")
        if len(candidates) > 1:
            raise ValueError("Export zip contains more than one conversations.json")
        with archive.open(candidates[0]) as handle:
            yield handle
