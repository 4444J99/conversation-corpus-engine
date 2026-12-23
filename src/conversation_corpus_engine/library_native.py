"""Read the estate's declared identities and available native bodies without mutation.

The estate index is the inventory authority, not a claim that every body is available.
Each inventory identity is emitted, including missing/unsupported sources. Native event
identity, rather than text equality, controls replay folding. Changed event payloads are
retained as revisions. Database digests cover selected records, never pretend to hash an
entire mutable multi-gigabyte source database.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import threading
import time
import zlib
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Iterator, Sequence
from datetime import datetime
from itertools import chain, groupby
from pathlib import Path
from typing import Any

from .archive_model import Conversation, Message, to_iso

READER = "library-native@1.1.2"
OPENCODE_V2_PARTS_READER = "library-native@1.1.3"
CURSOR_TRANSCRIPT_READER = "library-native@1.1.4"
GROK_TRANSCRIPT_READER = "library-native@1.1.8"
ANTIGRAVITY_LEGACY_READERS = frozenset(
    {"library-native@1.1.2", "library-native@1.1.5", "library-native@1.1.6", "library-native@1.1.7"}
)
ANTIGRAVITY_TRANSCRIPT_READER = "library-native@1.1.9"
# Antigravity compresses finished transcripts and chunks in place.
ANTIGRAVITY_TRANSCRIPT_NAMES = ("transcript_full.jsonl", "transcript_full.jsonl.zst")
_AntigravityBlock = tuple[str, str, str]
PROVIDERS = {
    "codex": "codex",
    "claude": "claudecode",
    "gemini": "geminicli",
    "opencode": "opencode",
    "antigravity": "antigravity",
    "copilot": "copilotcli",
    "cursor": "cursor",
    # "grok" is already the web export's provider; the agent-host CLI is its own.
    "grok": "grokcli",
}
MAX_DATABASE_ROWS = 100_000
SOURCE_TIMEOUT = 30


def _digest(value: Any) -> str:
    data = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    connection.execute("BEGIN")
    deadline = time.monotonic() + SOURCE_TIMEOUT
    connection.set_progress_handler(lambda: int(time.monotonic() > deadline), 10_000)
    return connection


def _role(value: Any) -> str:
    role = str(value or "system").lower()
    if role in {"human", "user"}:
        return "user"
    if role in {"assistant", "gemini", "model", "ai"}:
        return "assistant"
    return "tool" if role == "tool" else "system"


def _blocks(content: Any, role: str) -> Iterator[tuple[str, str, str, dict[str, Any]]]:
    """Yield textual blocks with channels; opaque images stay source evidence only."""
    channel = {"user": "typed", "assistant": "reply", "tool": "tool"}.get(role, "system")
    if isinstance(content, str):
        if content:
            yield role, channel, content, {}
    elif isinstance(content, list):
        for block in content:
            yield from _blocks(block, role)
    elif isinstance(content, dict):
        kind = str(content.get("type", ""))
        if kind in {"thinking", "reasoning"}:
            text = content.get("thinking", content.get("text", content.get("summary", "")))
            if isinstance(text, list):
                text = "\n".join(str(x.get("text", "")) for x in text if isinstance(x, dict))
            if text:
                yield "assistant", "thinking", str(text), {"kind": "reasoning"}
        elif (
            kind in {"tool_use", "tool_result", "tool", "functionCall", "functionResponse"}
            or "functionCall" in content
            or "functionResponse" in content
        ):
            yield (
                "tool",
                "tool",
                json.dumps(content, sort_keys=True, ensure_ascii=False),
                {"kind": "tool"},
            )
        elif isinstance(content.get("text"), str):
            yield role, channel, content["text"], {}
        elif "parts" in content:
            yield from _blocks(content["parts"], role)
        elif "content" in content:
            yield from _blocks(content["content"], role)


class _Body:
    def __init__(self, native_id: str, limit: int):
        self.native_id = native_id
        self.limit = limit
        self.messages: list[Message] = []
        self.findings: list[str] = []
        self.observations: list[dict[str, Any]] = []
        self.seen: dict[tuple[str, str], Message] = {}
        self.versions: dict[str, str] = {}
        self.read_paths: set[str] = set()
        self.parent: str | None = None
        self.opencode_v2_bodies: dict[tuple[str, str], dict[str, Message]] = defaultdict(dict)
        self.antigravity_transcript_seen = False
        self.antigravity_coverage: dict[int, list[list[_AntigravityBlock]]] = {}
        self.antigravity_steps: dict[str, int] = {}

    def finding(self, code: str, path: Path, detail: str = "") -> None:
        entry = f"{code}:{path}" + (f":{detail}" if detail else "")
        if entry not in self.findings:
            self.findings.append(entry)

    def identity(self, path: Path, evidence: dict[str, Any]) -> None:
        """Keep the native evidence that binds a declared source to its inventory identity."""
        for observation in self.observations:
            if observation["source_path"] == str(path):
                observation.setdefault("native_identity", evidence)

    def add(
        self,
        event: dict[str, Any],
        content: Any,
        role: str,
        locator: str,
        *,
        kind: str = "",
        ignore_blank: bool = False,
        covered_channels: frozenset[str] = frozenset(),
        step_index: int | None = None,
    ) -> list[Message]:
        observed: list[Message] = []
        # Only an explicit native ID can prove replay across distinct sources.
        # A line/key suffix alone conflates unrelated anonymous occurrences.
        native_event = str(event.get("id") or event.get("uuid") or event.get("call_id") or locator)
        timestamp = to_iso(event.get("timestamp") or event.get("ts") or event.get("time_created"))
        blocks = _blocks(content, role)
        if ignore_blank:
            blocks = (block for block in blocks if block[2].strip())
        for index, (resolved_role, channel, text, extra) in enumerate(blocks):
            if channel in covered_channels:
                continue
            identity = f"{kind}:{native_event}:{index}"
            signature = _digest([resolved_role, channel, text])
            location = {"source_locator": locator, "native_event_id": native_event}
            if (identity, signature) in self.seen:
                old = self.seen[(identity, signature)]
                if location not in old.meta["source_locations"]:
                    old.meta["source_locations"].append(location)
                observed.append(old)
                continue
            message_id = "native-" + _digest([self.native_id, identity])[:24]
            meta: dict[str, Any] = {
                "native_event_id": native_event,
                "source_locations": [location],
                **extra,
            }
            if identity in self.versions:
                meta["revision_of"] = message_id
                message_id += "-" + signature[:12]
            else:
                self.versions[identity] = signature
            for source, destination in (
                ("parentUuid", "parent_id"),
                ("parentId", "parent_id"),
                ("isSidechain", "sidechain"),
            ):
                if source in event:
                    meta[destination] = event[source]
            message = Message(
                id=message_id,
                role=resolved_role,
                channel=channel,
                text=text,
                ts=timestamp,
                meta=meta,
            )
            self.seen[(identity, signature)] = message
            if step_index is not None:
                self.antigravity_steps[message.id] = step_index
            self.messages.append(message)
            observed.append(message)
        return observed


def read_native_source_bytes(path: Path, limit: int) -> tuple[bytes, str]:
    """Return bounded decompressed bytes and the digest of the original file."""
    before = path.stat()
    if not stat.S_ISREG(before.st_mode):
        raise ValueError("source_not_regular_file")
    if before.st_size > limit:
        raise ValueError("source_too_large")
    # A source can change type between discovery and open. Never wait for a FIFO writer.
    with open(
        path, "rb", opener=lambda name, flags: os.open(name, flags | os.O_NONBLOCK)
    ) as handle:  # noqa: PTH123
        opened = os.fstat(handle.fileno())
        if not stat.S_ISREG(opened.st_mode):
            raise ValueError("source_not_regular_file")
        if (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
            raise ValueError("source_changed_during_read")
        raw = handle.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("source_too_large")
        digest = hashlib.sha256(raw).hexdigest()
        if path.suffix == ".gz":
            with gzip.GzipFile(fileobj=io.BytesIO(raw), mode="rb") as stream:
                raw = stream.read(limit + 1)
        elif path.suffix == ".zst":
            executable = shutil.which("zstd")
            if not executable:
                raise ValueError("zstd_unavailable")
            # Decode the file that was checked and hashed, never a path opened again.
            os.lseek(handle.fileno(), 0, os.SEEK_SET)
            with subprocess.Popen(
                [executable, "-q", "-d", "-c"],
                stdin=handle,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            ) as process:
                timer = threading.Timer(SOURCE_TIMEOUT, process.kill)
                timer.start()
                try:
                    assert process.stdout is not None
                    raw = process.stdout.read(limit + 1)
                    if len(raw) > limit:
                        process.kill()
                    code = process.wait(timeout=2)
                    if code and len(raw) <= limit:
                        raise ValueError("zstd_decode_failed_or_timeout")
                finally:
                    timer.cancel()
                    if process.poll() is None:
                        process.kill()
                        process.wait(timeout=2)
    if len(raw) > limit:
        raise ValueError("source_too_large")
    after = path.stat()
    if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
        after.st_dev,
        after.st_ino,
        after.st_size,
        after.st_mtime_ns,
    ):
        raise ValueError("source_changed_during_read")
    return raw, digest


def _codex_parents(payload: dict[str, Any]) -> list[str]:
    values = [
        payload.get(key) for key in ("parent_session_id", "forked_from_id", "parent_thread_id")
    ]
    source = payload.get("source")
    if isinstance(source, dict):
        subagent = source.get("subagent")
        spawn = subagent.get("thread_spawn") if isinstance(subagent, dict) else None
        if isinstance(spawn, dict):
            values.append(spawn.get("parent_thread_id"))
    return list(dict.fromkeys(value for value in values if isinstance(value, str) and value))


def validate_codex_headers(
    headers: Sequence[dict[str, Any]], native_id: str
) -> tuple[list[str], list[str]]:
    """Return direct parents and inherited header IDs after verifying the declared lineage."""
    identities = [header.get("id") or header.get("session_id") for header in headers]
    if not identities or identities[0] != native_id:
        raise ValueError("identity_mismatch")
    if any(not isinstance(identity, str) for identity in identities):
        raise ValueError("identity_mismatch")

    # A fork may contain inherited headers in any order. Each ancestor is trusted only
    # through a parent edge declared by a header whose identity has already been verified.
    edges: dict[str, set[str]] = defaultdict(set)
    for identity, header in zip(identities, headers, strict=True):
        edges[identity].update(_codex_parents(header))
    reachable = {native_id}
    frontier = [native_id]
    while frontier:
        discovered = edges.get(frontier.pop(), set()) - reachable
        reachable.update(discovered)
        frontier.extend(discovered)

    inherited = set(identities) - {native_id}
    if inherited - reachable:
        raise ValueError("identity_mismatch")
    return _codex_parents(headers[0]), sorted(inherited)


def _codex_event_mirrors(
    records: list[tuple[int, dict[str, Any]]], path: Path
) -> tuple[set[int], dict[tuple[int, int], dict[str, str]]]:
    """Pair textual representations one-to-one within this source, never by text alone."""
    by_id: dict[tuple[str, str, str], deque[tuple[int, int]]] = defaultdict(deque)
    by_time: dict[tuple[str, str, str], deque[tuple[int, int]]] = defaultdict(deque)
    anonymous_by_time: dict[tuple[str, str, str], deque[tuple[int, int]]] = defaultdict(deque)

    def identity(payload: dict[str, Any]) -> str:
        return str(payload.get("id") or payload.get("uuid") or payload.get("call_id") or "")

    def timestamp(record: dict[str, Any], payload: dict[str, Any]) -> str:
        value = (
            record.get("timestamp", payload.get("timestamp"))
            or payload.get("ts")
            or payload.get("time_created")
        )
        if not isinstance(value, str) or not ("T" in value or " " in value):
            return ""
        try:
            datetime.fromisoformat(value)
        except ValueError:
            return ""
        # Keep the exact token, including fractional seconds and offset spelling.
        # The legacy display timestamp formatter intentionally loses precision.
        return value

    for line, record in records:
        payload = record.get("payload")
        if (
            record.get("type") != "response_item"
            or not isinstance(payload, dict)
            or payload.get("type") != "message"
        ):
            continue
        native_id = identity(payload)
        when = timestamp(record, payload)
        for index, (role, channel, text, _) in enumerate(
            _blocks(payload.get("content", ""), _role(payload.get("role")))
        ):
            if role not in {"user", "assistant"} or channel not in {"typed", "reply"} or not text:
                continue
            candidate = (line, index)
            if native_id:
                by_id[(native_id, role, text)].append(candidate)
            if when:
                by_time[(when, role, text)].append(candidate)
                if not native_id:
                    anonymous_by_time[(when, role, text)].append(candidate)

    mirrors: dict[tuple[int, int], dict[str, str]] = {}
    event_lines: set[int] = set()

    def take(queue: deque[tuple[int, int]]) -> tuple[int, int] | None:
        while queue:
            candidate = queue.popleft()
            if candidate not in mirrors:
                return candidate
        return None

    for line, record in records:
        payload = record.get("payload")
        if record.get("type") != "event_msg" or not isinstance(payload, dict):
            continue
        kind = payload.get("type")
        text = payload.get("message")
        if kind not in {"user_message", "agent_message"} or not isinstance(text, str) or not text:
            continue
        role = "user" if kind == "user_message" else "assistant"
        native_id = identity(payload)
        when = timestamp(record, payload)
        candidate = take(by_id[(native_id, role, text)]) if native_id else None
        basis = "native_event_id"
        if candidate is None and when:
            # Conflicting explicit IDs are distinct even when their text/time agree.
            candidates = anonymous_by_time if native_id else by_time
            candidate = take(candidates[(when, role, text)])
            basis = "role_text_timestamp"
        if candidate is not None:
            locator = f"{path}#line-{line}"
            mirrors[candidate] = {
                "source_locator": locator,
                "native_event_id": native_id or locator,
                "mirror_match_basis": basis,
            }
            event_lines.add(line)
    return event_lines, mirrors


def _codex(records: list[tuple[int, dict[str, Any]]], path: Path, body: _Body) -> None:
    headers = [
        payload
        for _, record in records
        if record.get("type") == "session_meta"
        and isinstance(payload := record.get("payload"), dict)
        and (payload.get("id") or payload.get("session_id"))
    ]
    if headers:
        try:
            parents, inherited = validate_codex_headers(headers, body.native_id)
        except ValueError:
            body.finding("identity_mismatch", path)
            return
        if parents:
            body.parent = parents[0]
        body.identity(
            path,
            {
                "kind": "codex-session",
                "inventory_id": body.native_id,
                "primary_id": body.native_id,
                "declared_parent_ids": parents,
                "inherited_ids": inherited,
            },
        )
    event_mirrors, response_locations = _codex_event_mirrors(records, path)
    for line, record in records:
        payload = record.get("payload", record)
        if not isinstance(payload, dict):
            continue
        event = {**payload, "timestamp": record.get("timestamp", payload.get("timestamp"))}
        locator = f"{path}#line-{line}"
        if record.get("type") == "response_item":
            kind = payload.get("type")
            if kind == "message":
                observed = body.add(
                    event, payload.get("content", ""), _role(payload.get("role")), locator
                )
                for index, message in enumerate(observed):
                    mirror = response_locations.get((line, index))
                    if mirror and mirror not in message.meta["source_locations"]:
                        message.meta["source_locations"].append(mirror)
            elif kind in {
                "function_call",
                "custom_tool_call",
                "function_call_output",
                "custom_tool_call_output",
            }:
                value = payload.get("output", payload.get("arguments", payload.get("input", "")))
                body.add(
                    event,
                    value if isinstance(value, (str, list)) else json.dumps(value),
                    "tool",
                    locator,
                    kind=str(kind),
                )
            elif kind == "reasoning":
                if payload.get("summary"):
                    body.add(
                        event,
                        {"type": "reasoning", "summary": payload["summary"]},
                        "assistant",
                        locator,
                    )
                if payload.get("encrypted_content"):
                    body.finding("encrypted_reasoning_not_decoded", path)
        elif record.get("type") == "event_msg":
            kind = payload.get("type")
            role = "user" if kind == "user_message" else "assistant"
            if kind in {"user_message", "agent_message"} and line not in event_mirrors:
                body.add(
                    event,
                    payload.get("message", ""),
                    role,
                    locator,
                )
        elif record.get("type") == "compacted":
            body.finding("compaction_snapshot_retained_in_source", path)
            if isinstance(payload.get("message"), str) and payload["message"]:
                body.add(event, payload["message"], "system", locator, kind="compaction")


def _claude_session(record: dict[str, Any]) -> Any:
    """The session identity of a Claude record, accepting both spellings the producer accepts."""
    return record.get("sessionId") or record.get("session_id")


def _claude(records: list[tuple[int, dict[str, Any]]], path: Path, body: _Body) -> None:
    parent, separator, agent = body.native_id.partition("/agent/")
    composite = bool(separator and parent and agent and "/" not in agent)
    proven = composite and any(
        _claude_session(record) == parent and record.get("agentId") == agent
        for _, record in records
    )
    if proven:
        body.parent = parent
        body.identity(
            path,
            {
                "kind": "claude-subagent",
                "inventory_id": body.native_id,
                "parent_session_id": parent,
                "agent_id": agent,
            },
        )
    for line, record in records:
        if not composite and record.get("agentId"):
            continue  # a subagent record belongs to its own identity, not to the root body
        if not composite and record.get("isSidechain") is True:
            # Read as before (tagged as a sidechain), but never silently attributed to the parent.
            body.finding("sidechain_without_agent_identity", path, str(line))
        mismatch = (
            (
                not proven
                or (
                    bool(_claude_session(record) or record.get("agentId"))
                    and (_claude_session(record) != parent or record.get("agentId") != agent)
                )
            )
            if composite
            else bool(_claude_session(record) and _claude_session(record) != body.native_id)
        )
        if mismatch:
            body.finding("identity_mismatch", path, str(line))
            continue
        event = record.get("message", {})
        if isinstance(event, dict) and "content" in event:
            body.add(
                record,
                event["content"],
                _role(event.get("role", record.get("type"))),
                f"{path}#line-{line}",
            )
        elif record.get("type") in {"system", "summary"}:
            content = record.get("content", record.get("summary", record.get("message", "")))
            body.add(record, content, "system", f"{path}#line-{line}")


def _gemini_record(record: dict[str, Any], path: Path, body: _Body, locator: str) -> None:
    if record.get("sessionId") and record["sessionId"] != body.native_id:
        body.finding("identity_mismatch", path)
        return
    messages = record.get("messages")
    if isinstance(messages, list):
        for index, item in enumerate(messages):
            if isinstance(item, dict):
                _gemini_record(item, path, body, f"{locator}/messages/{index}")
    for op in ("$set", "$append", "$push"):
        patch = record.get(op)
        if not isinstance(patch, dict):
            continue
        for key, value in patch.items():
            if key == "messages" and isinstance(value, list):
                for index, item in enumerate(value):
                    if isinstance(item, dict):
                        _gemini_record(item, path, body, f"{locator}/{op}/{index}")
            elif key.startswith("messages"):
                if isinstance(value, dict) and ("content" in value or "type" in value):
                    _gemini_record(value, path, body, f"{locator}/{op}/{key}")
                else:
                    body.finding("unsupported_message_patch", path, key)
    if "content" in record:
        body.add(record, record["content"], _role(record.get("role", record.get("type"))), locator)
    if record.get("thoughts"):
        body.add(
            record,
            {"type": "thinking", "thinking": json.dumps(record["thoughts"], ensure_ascii=False)},
            "assistant",
            locator,
            kind="thoughts",
        )
    if record.get("toolCalls"):
        body.add(
            record,
            {"type": "tool", "calls": record["toolCalls"]},
            "tool",
            locator,
            kind="toolcalls",
        )


def _copilot(records: list[tuple[int, dict[str, Any]]], path: Path, body: _Body) -> None:
    for line, record in records:
        kind = str(record.get("type", ""))
        data = record.get("data", {})
        if not isinstance(data, dict):
            continue
        if (
            kind == "session.start"
            and data.get("sessionId")
            and data["sessionId"] != body.native_id
        ):
            body.finding("identity_mismatch", path)
            return
        locator = f"{path}#line-{line}"
        if kind in {"user.message", "assistant.message", "system.message"}:
            body.add(
                record, data.get("content", ""), _role(kind.split(".", maxsplit=1)[0]), locator
            )
        elif kind.startswith("tool."):
            body.add(
                record,
                json.dumps(data, sort_keys=True, ensure_ascii=False),
                "tool",
                locator,
                kind=kind,
            )
        elif kind in {"session.compaction_complete", "session.info"} and data.get("message"):
            body.add(record, data["message"], "system", locator, kind=kind)


def _cursor(
    records: list[tuple[int, dict[str, Any]]], path: Path, body: _Body, family: str = "cursor"
) -> None:
    sid = body.native_id
    if path.stem != sid and not (path.stem == f"0-{sid}" and path.parent.name == sid):
        body.finding("identity_mismatch", path)
        return
    body.identity(path, {"session_id": sid, "evidence": "transcript_filename"})
    for ordinal, (line, record) in enumerate(records, 1):
        locator = f"{path}#line-{line}"
        # Use the record's position after blank lines have been removed. The
        # locator still points to the actual source line in each copy.
        event = {**record, "id": record.get("id") or record.get("uuid") or f"record-{ordinal}"}
        if record.get("type") == "turn_ended":
            status = record.get("status")
            if not isinstance(status, str) or not status:
                body.finding(f"{family}_turn_status_missing", path, str(line))
                continue
            outcome = {"type": "turn_ended", "status": status}
            if record.get("error") is not None:
                outcome["error"] = record["error"]
            body.add(
                event,
                json.dumps(outcome, ensure_ascii=False, sort_keys=True),
                "system",
                locator,
                kind="turn_ended",
            )
            continue
        role = record.get("role")
        message = record.get("message")
        if role not in ("user", "assistant", "tool", "system") or not isinstance(message, dict):
            body.finding(f"unsupported_{family}_record", path, str(line))
            continue
        if not body.add(event, message.get("content"), role, locator, ignore_blank=True):
            body.finding(f"{family}_message_body_missing", path, str(line))


_ANTIGRAVITY_TEXT_KEYS = {
    "content",
    "parts",
    "text",
    "thinking",
    "summary",
    "tool_calls",
    "error",
    "functionCall",
    "functionResponse",
}


def _antigravity_only_text_key(block: dict[str, Any], key: str) -> bool:
    return block.keys() & _ANTIGRAVITY_TEXT_KEYS == {key}


def _antigravity_thinking_supported(value: Any) -> bool:
    return (
        value is None
        or isinstance(value, str)
        or (
            isinstance(value, list)
            and all(
                isinstance(part, dict)
                and isinstance(part.get("text"), str)
                and _antigravity_only_text_key(part, "text")
                for part in value
            )
        )
    )


def _antigravity_content_supported(value: Any) -> bool:
    if value is None or isinstance(value, str):
        return True
    if isinstance(value, list):
        return all(_antigravity_content_supported(part) for part in value)
    if not isinstance(value, dict):
        return False
    kind = value.get("type")
    if kind in ("thinking", "reasoning"):
        for key in ("thinking", "text", "summary"):
            if key in value:
                return _antigravity_only_text_key(value, key) and _antigravity_thinking_supported(
                    value[key]
                )
        return False
    if kind in ("tool_use", "tool_result", "tool", "functionCall", "functionResponse") or (
        "functionCall" in value or "functionResponse" in value
    ):
        return True
    if isinstance(value.get("text"), str):
        return _antigravity_only_text_key(value, "text")
    for key in ("parts", "content"):
        if key in value:
            return _antigravity_only_text_key(value, key) and _antigravity_content_supported(
                value[key]
            )
    return False


def _native_records(
    family: str,
    records: list[tuple[int, dict[str, Any]]],
    path: Path,
    body: _Body,
    *,
    transcript: dict[int, list[_AntigravityBlock]] | None = None,
) -> None:
    if family == "codex":
        _codex(records, path, body)
    elif family == "claude":
        _claude(records, path, body)
    elif family == "copilot":
        _copilot(records, path, body)
    elif family in ("cursor", "grok"):
        _cursor(records, path, body, family)
    elif family == "gemini":
        for line, record in records:
            _gemini_record(record, path, body, f"{path}#line-{line}")
    elif family == "antigravity":
        for line, record in records:
            if "step_index" in record:
                step = record.get("step_index")
                locator = f"{path}#line-{line}"
                if not isinstance(step, int) or isinstance(step, bool) or step < 0:
                    body.finding("invalid_transcript_step", path, str(line))
                    continue
                if transcript is not None and step in transcript:
                    body.finding("transcript_duplicate_step", path, str(step))
                kind = record.get("type")
                if kind not in {
                    "USER_INPUT",
                    "SYSTEM_MESSAGE",
                    "PLANNER_RESPONSE",
                    "GENERIC",
                    "ERROR_MESSAGE",
                    "CHECKPOINT",
                }:
                    body.finding("unsupported_transcript_step_type", path, str(step))
                if kind == "USER_INPUT" and record.get("source") != "USER_EXPLICIT":
                    body.finding("unrecognized_user_origin", path, str(step))
                role = (
                    "user"
                    if kind == "USER_INPUT" and record.get("source") == "USER_EXPLICIT"
                    else "assistant"
                    if kind == "PLANNER_RESPONSE"
                    else "tool"
                    if kind == "GENERIC"
                    else "system"
                )
                event = {"id": f"step-{step}", "timestamp": record.get("created_at")}
                content = record.get("content")
                thinking = record.get("thinking")
                if not _antigravity_content_supported(content):
                    body.finding("unsupported_transcript_content", path, str(step))
                observed = body.add(
                    event, content, role, locator, kind="antigravity-content", step_index=step
                )
                if not _antigravity_thinking_supported(thinking):
                    body.finding("unsupported_transcript_thinking", path, str(step))
                    thinking = (
                        [
                            part
                            for part in thinking
                            if isinstance(part, dict) and isinstance(part.get("text"), str)
                        ]
                        if isinstance(thinking, list)
                        else None
                    )
                if thinking:
                    observed += body.add(
                        event,
                        {"type": "thinking", "thinking": thinking},
                        "assistant",
                        locator,
                        kind="antigravity-thinking",
                        step_index=step,
                    )
                if record.get("tool_calls"):
                    observed += body.add(
                        event,
                        {"type": "tool_use", "calls": record["tool_calls"]},
                        "tool",
                        locator,
                        kind="antigravity-calls",
                        step_index=step,
                    )
                if record.get("error"):
                    observed += body.add(
                        event,
                        str(record["error"]),
                        "system",
                        locator,
                        kind="antigravity-error",
                        step_index=step,
                    )
                if transcript is not None:
                    transcript[step] = [
                        (message.role, message.channel, message.text)
                        for message in observed
                        if message.text.strip()
                    ]
                if record.get("truncated_fields"):
                    body.finding("transcript_truncated_fields", path, str(step))
            elif "messages" in record:
                for index, message in enumerate(record["messages"]):
                    if isinstance(message, dict):
                        body.add(
                            message,
                            message.get("content", message.get("text", "")),
                            _role(message.get("role")),
                            f"{path}#line-{line}/messages/{index}",
                        )
            elif "role" in record:
                body.add(
                    record,
                    record.get("content", record.get("text", "")),
                    _role(record["role"]),
                    f"{path}#line-{line}",
                )
    else:
        body.finding("unsupported_provider_body", path, family)


def _census_path(
    payload: dict[str, Any],
    native_id: str,
    object_key: str,
    path: Path,
    *,
    preserve_transcript: bool = False,
) -> Path | None:
    selected: Any = payload
    try:
        for part in object_key.split("/"):
            selected = selected[int(part)] if isinstance(selected, list) else selected[part]
    except (KeyError, ValueError, TypeError, IndexError):
        selected = None
    if not isinstance(selected, dict):
        sessions = payload.get("sessions", [])
        if isinstance(sessions, dict):
            selected = sessions.get(native_id)
        elif isinstance(sessions, list):
            selected = next(
                (
                    item
                    for item in sessions
                    if isinstance(item, dict)
                    and (item.get("session_id") or item.get("id")) == native_id
                ),
                None,
            )
    if not isinstance(selected, dict):
        return None
    value = (
        selected.get("relative_path")
        or selected.get("path")
        or selected.get("file_path")
        or selected.get("transcript_path")
    )
    if not isinstance(value, str) or not value:
        return None
    candidate = Path(value).expanduser()
    root = Path(payload.get("root_path") or path.parent).expanduser()
    candidate = candidate if candidate.is_absolute() else root / candidate
    try:
        resolved = candidate.resolve()
    except RuntimeError as exc:
        raise ValueError("census_path_unresolvable") from exc
    if not resolved.is_relative_to(root.resolve()):
        raise ValueError("census_path_escape")
    if preserve_transcript and candidate.name in ANTIGRAVITY_TRANSCRIPT_NAMES:
        if not candidate.parent.resolve().is_relative_to(root.resolve()):
            raise ValueError("census_path_escape")
        return candidate.absolute()
    return resolved


def _wire_fields(data: bytes) -> list[tuple[str, bytes]] | None:
    """Parse wire framing only. Never load or execute serialized objects or code."""
    position = 0
    occurrences: Counter[int] = Counter()
    fields: list[tuple[str, bytes]] = []

    def varint() -> int:
        nonlocal position
        value = 0
        for shift in range(0, 70, 7):
            if position >= len(data):
                raise ValueError("truncated protobuf varint")
            byte = data[position]
            position += 1
            value |= (byte & 127) << shift
            if byte < 128:
                return value
        raise ValueError("oversized protobuf varint")

    try:
        count = 0
        while position < len(data):
            count += 1
            if count > MAX_DATABASE_ROWS:
                return None
            tag = varint()
            number, wire = tag >> 3, tag & 7
            if not number or number >= 1 << 29:
                return None
            if wire == 0:
                varint()
            elif wire in {1, 5}:
                position += 8 if wire == 1 else 4
            elif wire == 2:
                size = varint()
                end = position + size
                if end > len(data):
                    return None
                identity = f"{number}[{occurrences[number]}]"
                occurrences[number] += 1
                fields.append((identity, data[position:end]))
                position = end
            else:
                return None
            if position > len(data):
                return None
    except ValueError:
        return None
    return fields


def _protobuf_strings(data: bytes, path: str = "", depth: int = 0) -> Iterator[tuple[str, str]]:
    """Recover printable UTF-8 leaves with wire paths, explicitly without role semantics.

    A protobuf length-delimited field may be bytes, text or a nested message. Complete
    valid framing is recursively inspected first. Unknown binary leaves stay in the
    preserved source; recovered strings are labeled partial evidence, never a decoded
    conversation. Recursion and field counts are bounded.
    """
    if depth > 16:
        return
    fields = _wire_fields(data)
    if fields:
        for identity, value in fields:
            yield from _protobuf_strings(value, f"{path}.{identity}".lstrip("."), depth + 1)
    elif depth:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return
        if text.strip() and all(
            character.isprintable() or character in "\t\r\n" for character in text
        ):
            yield path, text


def _protobuf_mirror_text_accounted_for(data: bytes, leaves: list[tuple[str, str]]) -> bool:
    """Require a direct text match for every nonempty field of an untyped wire row.

    A byte string with valid wire framing might be nested data or text containing
    control characters. Recover its printable leaves for display, but keep the finding.
    """
    fields = [(path, value) for path, value in (_wire_fields(data) or []) if value]
    return (
        bool(fields)
        and fields == [(path, text.encode("utf-8")) for path, text in leaves]
        and all(_wire_fields(value) is None for _, value in fields)
    )


def _opencode_v2(rows: Iterator[dict[str, Any]], path: Path, body: _Body) -> None:
    for message_id, parts in groupby(rows, key=lambda row: row["id"]):
        header = next(parts)
        event = {"id": message_id, "timestamp": header["time_created"]}
        locator = f"{path}#session_message/{message_id}"
        role = _role(header["type"])
        try:
            data = json.loads(header["data"])
        except (ValueError, TypeError):
            data = None
        if not isinstance(data, dict):
            body.finding("invalid_opencode_message", path, message_id)
            data = {}
        split_channels: set[str] = set()
        for part in chain((header,), parts):
            ordinal = part.get("part_ordinal")
            if ordinal is None:
                continue
            part_ref = f"{message_id}/{ordinal}"
            try:
                payload = json.loads(part["part_data"])
            except (ValueError, TypeError):
                payload = None
            if not isinstance(payload, dict):
                body.finding("invalid_opencode_part", path, part_ref)
                continue
            payload["type"] = part["part_type"]
            observed = body.add(
                {**event, "id": part_ref},
                payload,
                role,
                f"{path}#session_part/{part_ref}",
                kind="v2-part",
                ignore_blank=True,
            )
            if observed:
                body.opencode_v2_bodies[(message_id, "split")].update((m.id, m) for m in observed)
                split_channels.update(message.channel for message in observed)

        # A readable tool or reasoning part can coexist with an inline reply.
        # Use the split layout for the channels it actually carries.
        observed = body.add(
            event,
            data.get("content"),
            role,
            locator,
            kind="v2",
            ignore_blank=True,
            covered_channels=frozenset(split_channels),
        )
        summary = body.add(
            event,
            data.get("text"),
            role,
            locator,
            kind="v2",
            ignore_blank=True,
            covered_channels=frozenset(split_channels | {message.channel for message in observed}),
        )
        inline = observed + summary
        if inline:
            body.opencode_v2_bodies[(message_id, "inline")].update((m.id, m) for m in inline)
        # Some v2 rows are lifecycle events (e.g. idle), with no conversation body.
        if not (split_channels or inline) and role in {"user", "assistant", "tool"}:
            body.finding("opencode_message_body_missing", path, message_id)
        if data.get("error"):
            body.add(
                event,
                json.dumps(data["error"], sort_keys=True),
                "system",
                f"{locator}/error",
                kind="error",
            )


def _fold_opencode_v2_mirrors(body: _Body) -> None:
    positions = {message.id: i for i, message in enumerate(body.messages)}
    duplicates = set()
    replacements: dict[str, list[Message]] = {}
    for (message_id, layout), split in body.opencode_v2_bodies.items():
        if layout != "split":
            continue
        inline = body.opencode_v2_bodies.get((message_id, "inline"))
        if not inline:
            continue
        # Match the inline body in order while skipping split-only blocks.
        # A different inline sequence is evidence, even if some text agrees.
        remaining = iter(split.values())
        mirrors = []
        for message in inline.values():
            part = next(
                (
                    candidate
                    for candidate in remaining
                    if (candidate.role, candidate.channel, candidate.text)
                    == (message.role, message.channel, message.text)
                ),
                None,
            )
            if part is None:
                break
            mirrors.append((part, message))
        if len(mirrors) != len(inline):
            continue
        for part, mirror in mirrors:
            locations = part.meta["source_locations"]
            locations.extend(loc for loc in mirror.meta["source_locations"] if loc not in locations)
        # Keep the native split sequence at the logical message's first
        # occurrence, including when later turns existed only in the inline copy.
        anchor = min(chain(split, inline), key=positions.__getitem__)
        replacements[anchor] = list(split.values())
        duplicates.update(split)
        duplicates.update(inline)
    if replacements:
        ordered = []
        for message in body.messages:
            if message.id in replacements:
                ordered.extend(replacements[message.id])
            elif message.id not in duplicates:
                ordered.append(message)
        body.messages = ordered


def _database(path: Path, family: str, body: _Body, observation: dict[str, Any]) -> None:
    connection = _connect(path)
    selected_digest = hashlib.sha256()
    used_bytes = 0

    def rows(sql: str, parameters: tuple[Any, ...] = ()) -> Iterator[dict[str, Any]]:
        nonlocal used_bytes
        for index, row in enumerate(connection.execute(sql, parameters)):
            if index >= MAX_DATABASE_ROWS:
                body.finding("database_row_limit", path)
                break
            value = dict(row)
            used_bytes += len(json.dumps(value, default=str).encode("utf-8"))
            if used_bytes > body.limit:
                body.finding("source_too_large", path)
                break
            selected_digest.update(json.dumps(value, sort_keys=True, default=str).encode("utf-8"))
            selected_digest.update(b"\n")
            yield value

    try:
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if family == "codex" and "threads" in tables:
            observation["content_role"] = "native-metadata"
            for row in rows("SELECT id,rollout_path FROM threads WHERE id=?", (body.native_id,)):
                candidate = Path(row["rollout_path"]).expanduser()
                if not candidate.resolve().is_relative_to(path.parent.resolve()):
                    body.finding("native_path_escape", path)
                    continue
                if (
                    not candidate.exists()
                    and candidate.with_suffix(candidate.suffix + ".zst").is_file()
                ):
                    candidate = candidate.with_suffix(candidate.suffix + ".zst")
                    if not candidate.resolve().is_relative_to(path.parent.resolve()):
                        body.finding("native_path_escape", path)
                        continue
                _read_source(candidate, family, body, f"threads/{body.native_id}/rollout_path")
        elif family == "copilot" and "turns" in tables:
            for row in rows(
                "SELECT id,turn_index,user_message,assistant_response,timestamp FROM turns WHERE session_id=? ORDER BY turn_index,id",
                (body.native_id,),
            ):
                for field, role in (("user_message", "user"), ("assistant_response", "assistant")):
                    if row[field]:
                        body.add(
                            {"id": f"turn-{row['id']}-{role}", "timestamp": row["timestamp"]},
                            row[field],
                            role,
                            f"{path}#turns/{row['id']}/{field}",
                        )
            if "forge_trajectory_events" in tables:
                for row in rows(
                    "SELECT id,tool_call_id,turn_index,event_type,command,output,exit_code,created_at FROM forge_trajectory_events WHERE session_id=? ORDER BY id",
                    (body.native_id,),
                ):
                    body.add(
                        {"id": f"tool-{row['id']}", "timestamp": row["created_at"]},
                        json.dumps(row, sort_keys=True, ensure_ascii=False),
                        "tool",
                        f"{path}#forge_trajectory_events/{row['id']}",
                    )
            if "checkpoints" in tables:
                for row in rows(
                    "SELECT id,checkpoint_number,title,overview,history,work_done,technical_details,important_files,next_steps,created_at FROM checkpoints WHERE session_id=? ORDER BY checkpoint_number,id",
                    (body.native_id,),
                ):
                    content = "\n\n".join(
                        f"{key}: {value}"
                        for key, value in row.items()
                        if value and key not in {"id", "checkpoint_number", "created_at"}
                    )
                    body.add(
                        {"id": f"checkpoint-{row['id']}", "timestamp": row["created_at"]},
                        content,
                        "system",
                        f"{path}#checkpoints/{row['id']}",
                        kind="checkpoint",
                    )
        elif family == "opencode":
            if {"message", "part"} <= tables:
                for row in rows(
                    "SELECT m.id, m.time_created, m.data AS info, p.id AS part_id, p.data AS content FROM message m LEFT JOIN part p ON p.message_id=m.id WHERE m.session_id=? ORDER BY m.time_created,m.id,p.time_created,p.id",
                    (body.native_id,),
                ):
                    info = json.loads(row["info"])
                    if row["content"]:
                        event = {
                            "id": row["part_id"] or row["id"],
                            "timestamp": row["time_created"],
                        }
                        body.add(
                            event,
                            json.loads(row["content"]),
                            _role(info.get("role")),
                            f"{path}#part/{row['part_id']}",
                            kind="legacy",
                        )
            if {"session_message", "session_part"} <= tables:
                observation["reader"] = OPENCODE_V2_PARTS_READER
                _opencode_v2(
                    rows(
                        """
                        SELECT m.id,m.type,m.seq,m.time_created,m.data,
                               p.ordinal AS part_ordinal,p.type AS part_type,p.data AS part_data
                        FROM session_message m
                        LEFT JOIN session_part p
                          ON p.session_id=m.session_id AND p.message_id=m.id
                        WHERE m.session_id=?
                        ORDER BY m.seq,m.id,p.ordinal
                        """,
                        (body.native_id,),
                    ),
                    path,
                    body,
                )
            elif "session_message" in tables:
                _opencode_v2(
                    rows(
                        "SELECT id,type,seq,time_created,data FROM session_message WHERE session_id=? ORDER BY seq,id",
                        (body.native_id,),
                    ),
                    path,
                    body,
                )
            if not ({"message", "session_message"} & tables):
                body.finding("unsupported_database_schema", path)
        elif family == "antigravity":
            _antigravity_database(connection, tables, rows, path, body, observation)
        else:
            body.finding("unsupported_database_provider", path, family)
        observation["sha256"] = selected_digest.hexdigest()
        observation["hash_scope"] = "selected-native-records"
    finally:
        connection.close()


def _antigravity_database(
    connection: sqlite3.Connection,
    tables: set[str],
    rows: Callable[..., Iterator[dict[str, Any]]],
    path: Path,
    body: _Body,
    observation: dict[str, Any],
) -> None:
    coverage = body.antigravity_coverage if not body.findings else {}
    before_findings = len(body.findings)
    if "steps" in tables:
        ids = set()
        if "trajectory_meta" in tables:
            columns = {r[1] for r in connection.execute("PRAGMA table_info(trajectory_meta)")}
            identity = "cascade_id" if "cascade_id" in columns else "trajectory_id"
            ids = {
                str(r[0]) for r in connection.execute(f'SELECT "{identity}" FROM trajectory_meta')
            }
            if ids and body.native_id not in ids:
                body.finding("identity_mismatch", path)
                return

        remaining: dict[int, Counter[_AntigravityBlock]] = {}
        if ids == {body.native_id}:
            for index, copies in coverage.items():
                combined: Counter[_AntigravityBlock] = Counter()
                for sequence in copies:
                    combined |= Counter(sequence)
                remaining[index] = combined

        def covered(index: int, blocks: Iterator[_AntigravityBlock]) -> bool:
            available = remaining.get(index)
            ordered = list(blocks)
            required = Counter(ordered)
            if available is None or not required or not required <= available:
                return False
            for sequence in coverage[index]:
                candidates = iter(sequence)
                if all(any(candidate == block for candidate in candidates) for block in ordered):
                    available.subtract(required)
                    return True
            return False

        def covered_wire_text(index: int, leaves: list[tuple[str, str]]) -> bool:
            available = remaining.get(index)
            if available is None:
                return False
            required = Counter(text for _, text in leaves)
            consumed: Counter[_AntigravityBlock] = Counter()
            for block, count in available.items():
                text = block[2]
                matched = min(count, required[text])
                consumed[block] = matched
                required[text] -= matched
            if required.total():
                return False
            available.subtract(consumed)
            return True

        saw_row = False
        for row in rows("SELECT idx,step_payload FROM steps ORDER BY idx"):
            saw_row = True
            idx = row["idx"]
            valid_idx = isinstance(idx, int) and idx >= 0
            if not valid_idx:
                body.finding("invalid_database_step_index", path)
            value = row["step_payload"]
            try:
                payload = json.loads(value)
            except (ValueError, TypeError, UnicodeDecodeError):
                leaves = list(_protobuf_strings(value)) if isinstance(value, bytes) else []
                if (
                    valid_idx
                    and isinstance(value, bytes)
                    and _protobuf_mirror_text_accounted_for(value, leaves)
                    and covered_wire_text(idx, leaves)
                ):
                    continue
                for field_path, text in leaves:
                    for recovered in body.add(
                        {"id": f"step-{idx}-{field_path}"},
                        text,
                        "system",
                        f"{path}#steps/{idx}/wire/{field_path}",
                        kind="protobuf-leaf",
                        step_index=idx if valid_idx else None,
                    ):
                        recovered.meta.update(
                            source_encoding="protobuf-wire",
                            protobuf_field_path=field_path,
                            semantic_role="unknown",
                        )
                body.finding(
                    "protobuf_text_recovered_without_schema"
                    if leaves
                    else "unsupported_binary_step_payload",
                    path,
                )
                continue
            if not isinstance(payload, dict):
                body.finding("unsupported_database_step_payload", path)
                continue
            content = payload.get("content", payload.get("text", ""))
            role = _role(payload.get("role"))
            supported = _antigravity_content_supported(content)
            if not supported:
                body.finding("unsupported_database_step_content", path)
            if (
                valid_idx
                and supported
                and covered(
                    idx,
                    ((role, channel, text) for role, channel, text, _ in _blocks(content, role)),
                )
            ):
                continue
            if body.antigravity_transcript_seen:
                body.finding("uncovered_database_step", path, str(idx))
            body.add(
                {"id": f"step-{idx}"},
                content,
                role,
                f"{path}#steps/{idx}",
                step_index=idx if valid_idx else None,
            )
        if saw_row and remaining and len(body.findings) == before_findings:
            observation["mirror_coverage"] = "transcript_text"
    elif "conversation_summaries" in tables:
        counts = [
            row["step_count"]
            for row in rows(
                "SELECT conversation_id,title,preview,step_count,last_modified_time,parent_conversation_id FROM conversation_summaries WHERE conversation_id=?",
                (body.native_id,),
            )
        ]
        if (
            coverage
            and counts
            and all(isinstance(n, int) and 0 <= n <= len(coverage) for n in counts)
        ):
            if len(body.findings) == before_findings:
                observation["mirror_coverage"] = "transcript_steps"
        else:
            body.finding("summary_metadata_only", path)
    else:
        body.finding("unsupported_database_schema", path)


def _antigravity_chunks(path: Path, raw: bytes, body: _Body, observation: dict[str, Any]) -> bytes:
    chunk_dir = path.parent / "chunks" / "transcript_full"
    try:
        chunks = sorted(
            child
            for child in chunk_dir.iterdir()
            if child.name.removesuffix(".zst").endswith(".jsonl")
            and not child.name.startswith("._")
        )
        # A chunk caught while it was being compressed has both forms: the plain one wins.
        plain = {chunk.name for chunk in chunks if chunk.suffix == ".jsonl" and chunk.is_file()}
        chunks = [
            chunk
            for chunk in chunks
            if chunk.name.removesuffix(".zst") not in plain or chunk.name in plain
        ]
    except FileNotFoundError:
        if chunk_dir.is_symlink():
            body.finding("transcript_chunk_directory_unreadable", path)
        return raw
    except OSError:
        body.finding("transcript_chunk_directory_unreadable", path)
        return raw
    if not chunks:
        return raw
    try:
        logs = path.parent.resolve(strict=True)
        targets = [chunk.resolve(strict=True) for chunk in chunks]
    except (OSError, RuntimeError):
        body.finding("transcript_chunk_unreadable", path)
        return raw
    if any(not target.is_relative_to(logs) for target in targets):
        body.finding("transcript_chunk_path_escape", path)
        return raw
    if any(not chunk.is_file() for chunk in chunks):
        body.finding("transcript_chunk_not_regular_file", path)
        return raw
    numbers = [chunk.name.removesuffix(".zst").removesuffix(".jsonl") for chunk in chunks]
    if any(not number.isascii() or not number.isdecimal() for number in numbers) or [
        int(number) for number in numbers
    ] != list(range(len(chunks))):
        body.finding("transcript_chunk_sequence", path)
    try:
        joined = bytearray()
        for chunk in chunks:
            joined.extend(read_native_source_bytes(chunk, body.limit - len(joined))[0])
    except (OSError, ValueError):
        body.finding("transcript_chunk_unreadable", path)
        return raw
    if joined == raw:
        observation["chunks_match"] = True
    elif joined.startswith(raw):
        observation.update(
            chunks_extended=True,
            sha256=hashlib.sha256(joined).hexdigest(),
            hash_scope="ordered-chunk-bytes",
            size_bytes=len(joined),
        )
        return bytes(joined)
    else:
        body.finding("transcript_chunk_mismatch", path)
    return raw


def _read_source(
    path: Path, family: str, body: _Body, object_key: str = "", depth: int = 0
) -> None:
    identity = str(path)
    # Each census row is resolved on its own, so distinct rows of one census stay distinct reads.
    read_key = (
        f"{identity}\0{object_key}"
        if path.suffix == ".json" and "sessions/" in object_key
        else identity
    )
    observation: dict[str, Any] = {
        "source_path": identity,
        "object_key": object_key,
        "reader": (
            CURSOR_TRANSCRIPT_READER
            if family == "cursor"
            else GROK_TRANSCRIPT_READER
            if family == "grok"
            else ANTIGRAVITY_TRANSCRIPT_READER
            if family == "antigravity"
            else READER
        ),
    }
    if observation in body.observations:
        return
    if read_key in body.read_paths:
        previous = next((item for item in body.observations if item["source_path"] == identity), {})
        body.observations.append({**previous, **observation})
        return
    body.observations.append(observation)
    if depth > 3:
        body.finding("source_reference_depth_limit", path)
        return
    body.read_paths.add(read_key)
    try:
        if path.is_dir():
            files = [
                p
                for name in (
                    "events.jsonl",
                    "session.jsonl",
                    "messages.jsonl",
                    "conversation.json",
                    "messages.json",
                )
                if (p := path / name).is_file()
            ]
            if not files:
                body.finding("directory_has_no_supported_transcript", path)
            for child in files:
                if not child.resolve().is_relative_to(path.resolve()):
                    body.finding("directory_source_escape", child)
                    continue
                _read_source(child, family, body, depth=depth + 1)
            return
        if not path.is_file():
            body.finding("source_missing", path)
            return
        if path.suffix in {".db", ".sqlite", ".sqlite3"}:
            _database(path, family, body, observation)
            return
        base_suffix = path.with_suffix("").suffix if path.suffix in {".gz", ".zst"} else path.suffix
        if base_suffix not in {".json", ".jsonl"} and not (
            family == "antigravity" and base_suffix in {".txt", ".md"}
        ):
            body.finding("unsupported_source_format", path)
            return
        transcript = None
        before_findings = len(body.findings)
        if family == "antigravity" and (
            path.name in ANTIGRAVITY_TRANSCRIPT_NAMES or object_key == "transcript"
        ):
            body.antigravity_transcript_seen = True
            transcript = {}
            if (
                path.name not in ANTIGRAVITY_TRANSCRIPT_NAMES
                or path.parent.name != "logs"
                or path.parent.parent.name != ".system_generated"
                or path.parent.parent.parent.name != body.native_id
            ):
                body.finding("transcript_identity_unverified", path)
            elif not path.resolve().is_relative_to(path.parent.resolve()):
                body.finding("transcript_path_escape", path)
                return
        raw, digest = read_native_source_bytes(path, body.limit)
        observation.update(sha256=digest, hash_scope="source-file", size_bytes=path.stat().st_size)
        if transcript is not None:
            raw = _antigravity_chunks(path, raw, body, observation)
        text = raw.decode("utf-8")
        if base_suffix == ".jsonl":
            records = []
            # JSONL framing uses LF (including CRLF), not Unicode text boundaries.
            # A literal Unicode separator can occur inside a valid JSON string.
            for number, line in enumerate(text.split("\n"), 1):
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                    if isinstance(record, dict):
                        records.append((number, record))
                    else:
                        body.finding("invalid_record_shape", path, str(number))
                except json.JSONDecodeError:
                    body.finding("invalid_json", path, str(number))
            _native_records(family, records, path, body, transcript=transcript)
            if transcript is not None:
                if any("step_index" not in record for _, record in records):
                    body.finding("transcript_missing_step_index", path)
                if not transcript or min(transcript) != 0 or len(transcript) != max(transcript) + 1:
                    body.finding("transcript_missing_steps", path)
                if len(body.findings) == before_findings:
                    for step, blocks in transcript.items():
                        body.antigravity_coverage.setdefault(step, []).append(blocks)
        elif base_suffix == ".json":
            payload = json.loads(text)
            if isinstance(payload, dict) and (
                "sessions" in payload
                or object_key.startswith("sessions/")
                or "/sessions/" in object_key
            ):
                resolved = _census_path(
                    payload,
                    body.native_id,
                    object_key,
                    path,
                    preserve_transcript=family == "antigravity",
                )
                if resolved:
                    _read_source(resolved, family, body, depth=depth + 1)
                else:
                    body.finding("census_without_transcript_path", path)
            elif isinstance(payload, dict):
                _native_records(family, [(1, payload)], path, body)
            elif isinstance(payload, list):
                _native_records(
                    family,
                    [(i + 1, r) for i, r in enumerate(payload) if isinstance(r, dict)],
                    path,
                    body,
                )
            else:
                body.finding("unsupported_json_shape", path)
        elif family == "antigravity" and base_suffix in {".txt", ".md"}:
            body.add({"id": "text-artifact"}, text, "system", str(path), kind="artifact")
            body.finding("text_artifact_not_native_transcript", path)
        else:
            body.finding("unsupported_source_format", path)
    except (
        OSError,
        EOFError,
        ValueError,
        TypeError,
        zlib.error,
        sqlite3.Error,
        subprocess.SubprocessError,
    ) as exc:
        body.finding("source_error", path, str(exc))


def iter_estate(
    database: Path, *, report: dict[str, Any] | None = None, max_source_bytes: int = 536870912
) -> Iterator[Conversation]:
    """Yield every inventory identity, attaching real bodies or explicit coverage findings.

    ``max_source_bytes`` bounds both decompressed files and selected SQL records per source.
    No source is written and no arbitrary account/credential tables are queried. ``full``
    means all supported text in the declared observations was read; it is not an assertion
    about undiscovered estate data. Reports contain counts only, never transcript text.
    """
    if max_source_bytes < 1:
        raise ValueError("max_source_bytes must be positive")
    report = report if report is not None else {}
    counters: Counter[str] = Counter()
    families: Counter[str] = Counter()
    findings: Counter[str] = Counter()
    connection = _connect(Path(database))
    try:
        # The inventory query is independent of per-source deadlines and may stream for hours.
        connection.set_progress_handler(None, 0)
        observations: dict[tuple[str, str], list[tuple[str, str]]] = defaultdict(list)
        table_names = {
            r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "source_observations" in table_names:
            for row in connection.execute(
                "SELECT agent_family,native_id,source_path,object_key FROM source_observations ORDER BY agent_family,native_id,source_path,object_key"
            ):
                observations[(row["agent_family"], row["native_id"])].append(
                    (row["source_path"], row["object_key"])
                )
        for row in connection.execute("SELECT * FROM sessions ORDER BY agent_family,session_id"):
            record = dict(row)
            family = str(record["agent_family"])
            native_id = str(record["session_id"])
            body = _Body(native_id, max_source_bytes)
            if family == "copilot" and native_id.startswith("."):
                body.finding(
                    "inventory_artifact_not_native_session",
                    Path(record.get("custody_path") or database),
                )
            declared = observations.get((family, native_id), [])
            custody = record.get("custody_path")
            if custody and not any(path == custody for path, _ in declared):
                declared = [(custody, "custody_path"), *declared]
            if family == "antigravity":
                declared.sort(
                    key=lambda item: (
                        item[1] != "transcript"
                        and "sessions/" not in item[1]
                        and Path(item[0]).name not in ANTIGRAVITY_TRANSCRIPT_NAMES
                    )
                )
            for source, key in declared:
                _read_source(Path(source).expanduser(), family, body, str(key))
            if body.opencode_v2_bodies:
                _fold_opencode_v2_mirrors(body)
            if body.antigravity_transcript_seen and body.antigravity_steps:
                # Transcript observations are read first for mirror coverage. A
                # stable sort merges recovered steps without moving unindexed evidence.
                steps = body.antigravity_steps
                indexed = iter(
                    sorted((m for m in body.messages if m.id in steps), key=lambda m: steps[m.id])
                )
                body.messages = [next(indexed) if m.id in steps else m for m in body.messages]
            if not declared:
                body.finding("no_declared_source", Path(database))
            status = (
                "metadata_only" if not body.messages else "partial" if body.findings else "full"
            )
            if not body.messages and not body.findings:
                body.finding("no_textual_messages", Path(custody or database))
            primary = next((item for item in body.observations if item.get("sha256")), {})
            provenance = {
                "source_file": primary.get("source_path", str(custody or database)),
                "source_sha256": primary.get("sha256", ""),
                "hash_scope": primary.get("hash_scope", "unmeasured"),
                "reader": (
                    OPENCODE_V2_PARTS_READER
                    if any(o["reader"] == OPENCODE_V2_PARTS_READER for o in body.observations)
                    else CURSOR_TRANSCRIPT_READER
                    if family == "cursor"
                    else GROK_TRANSCRIPT_READER
                    if family == "grok"
                    else ANTIGRAVITY_TRANSCRIPT_READER
                    if family == "antigravity"
                    else READER
                ),
                "inventory_database": str(database),
            }
            item = Conversation(
                provider=PROVIDERS.get(family, family),
                source_id=native_id,
                title=record.get("prompt_title") or f"{family} session {native_id}",
                created=to_iso(record.get("started_at")),
                updated=to_iso(record.get("ended_at")),
                collection=record.get("project_root") or "",
                messages=body.messages,
                provenance=provenance,
                extra={
                    "wing": "ai",
                    "lane": "coding",
                    "body_status": status,
                    "native_id": native_id,
                    "parent_session_id": body.parent or record.get("parent_session_id"),
                    "source_observations": body.observations,
                    "findings": body.findings,
                    "metadata_snippet": record.get("prompt_snippet") or "",
                    "session_kind": record.get("session_kind", "unknown"),
                },
            )
            counters["records"] += 1
            counters[status] += 1
            counters["messages"] += len(body.messages)
            counters["source_findings"] += len(body.findings)
            findings.update(value.split(":", 1)[0] for value in body.findings)
            families[family] += 1
            report.update(dict(counters))
            report["families"] = dict(families)
            report["findings"] = dict(findings)
            yield item
    finally:
        connection.close()
