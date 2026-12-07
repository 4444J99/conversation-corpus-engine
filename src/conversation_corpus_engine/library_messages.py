"""Bounded reads of a Messages capture alongside the published library."""

from __future__ import annotations

from collections.abc import Iterator
from heapq import nlargest
from operator import itemgetter
from pathlib import Path
from typing import Any

from .archive_model import SCHEMA, iter_jsonl

CAPTURE_FILE = Path("provider-imessage", "collection-imessage-conversations.jsonl")
MAX_HITS = 100
MAX_READ_CHARS = 16_000
PREVIEW_CHARS = 200


def _rows(root: Path) -> Iterator[dict[str, Any]]:
    path = root.expanduser() / CAPTURE_FILE
    try:
        if not path.is_file():
            raise FileNotFoundError(path)
        for row in iter_jsonl(path):
            if not isinstance(row, dict) or (row.get("schema"), row.get("provider")) != (
                SCHEMA,
                "imessage",
            ):
                raise ValueError("expected an archive-conversation.v2 imessage capture")
            yield row
    except OSError as error:
        raise ValueError(f"Messages capture unavailable under {root}") from error


def _from_me(message: dict[str, Any]) -> bool | None:
    value = message["meta"].get("from_me")
    return value if isinstance(value, bool) else None


def _location(row: dict[str, Any], message: dict[str, Any]) -> dict[str, Any]:
    return {
        "provider": row["provider"],
        "uid": row["uid"],
        "message_id": message["id"],
        "chat": row["title"],
        "timestamp": message["ts"],
        "sender": message["meta"].get("sender", ""),
        "from_me": _from_me(message),
    }


def _matches(
    root: Path, words: list[str], who: str
) -> Iterator[tuple[tuple[str, int, str, str], dict[str, Any]]]:
    wanted = {"any": None, "me": True, "others": False}[who]
    for row in _rows(root):
        for message in row["messages"]:
            if wanted is not None and _from_me(message) is not wanted:
                continue
            text = message["text"]
            folded = text.casefold()
            if all(word in folded for word in words):
                location = _location(row, message)
                order = message["meta"].get("order", 0)
                key = (
                    location["timestamp"],
                    order if isinstance(order, int) else 0,
                    location["message_id"],
                    location["uid"],
                )
                yield key, {**location, "preview": text[:PREVIEW_CHARS]}


def search_messages(
    root: Path, query: str, *, who: str = "any", limit: int = 20
) -> list[dict[str, Any]]:
    words = query.casefold().split()
    if not words:
        raise ValueError("library messages search needs a nonempty query")
    if not 1 <= limit <= MAX_HITS:
        raise ValueError(f"library messages search limit must be between 1 and {MAX_HITS}")
    matches = nlargest(limit, _matches(root, words, who), key=itemgetter(0))
    return [result for _, result in matches]


def read_message(
    root: Path, uid: str, message_id: str, *, offset: int = 0, limit: int = 4_000
) -> dict[str, Any]:
    if offset < 0 or not 1 <= limit <= MAX_READ_CHARS:
        raise ValueError(
            f"library messages read needs a nonnegative offset and a limit from 1 to {MAX_READ_CHARS}"
        )
    for row in _rows(root):
        if row["uid"] != uid:
            continue
        for message in row["messages"]:
            if message["id"] == message_id:
                text = message["text"]
                end = offset + limit
                return {
                    **_location(row, message),
                    "text": text[offset:end],
                    "offset": offset,
                    "next_offset": end if end < len(text) else None,
                }
        break
    raise ValueError("message not found in the specified capture record")
