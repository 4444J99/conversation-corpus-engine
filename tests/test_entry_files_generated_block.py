"""Each entry file keeps exactly one pointer to the generated ORGANVM context.

Every agent session loads `CLAUDE.md`, `AGENTS.md` or `GEMINI.md` whole. The generator wrote a block
of 1,430 words between its sentinels into each; the copy here was last refreshed 2026-04-14 and was
still loaded on every session on 2026-12-29, when it moved to `docs/organvm-context.md`. Only a
pointer stays, so a generator run that writes the full block back fails here. So does losing the
pointer: an entry file that is deleted, or that drops its sentinels, no longer says where the
context went.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ENTRY_FILES = ("CLAUDE.md", "AGENTS.md", "GEMINI.md")
START, END = "<!-- ORGANVM:AUTO:START -->", "<!-- ORGANVM:AUTO:END -->"
BLOCK = re.compile(re.escape(START) + r"(.*?)" + re.escape(END), re.DOTALL)
POINTER_MAX_WORDS = 60
POINTED = re.compile(r"`(docs/[^`\s]+\.md)`")


def violations(text: str) -> list[str]:
    """Why `text` may not be an entry file: it holds one generated block, and that block is a pointer."""
    starts, ends = text.count(START), text.count(END)
    if (starts, ends) != (1, 1):
        return [f"expected one generated-block sentinel pair, found {starts} start and {ends} end"]
    blocks = BLOCK.findall(text)
    if not blocks:
        return ["generated-block sentinels out of order"]
    words = len(blocks[0].split())
    if words > POINTER_MAX_WORDS:
        return [f"generated block is {words} words; a pointer is at most {POINTER_MAX_WORDS}"]
    if not POINTED.findall(blocks[0]):
        return ["generated block names no docs/*.md file"]
    return []


def entry_files() -> list[Path]:
    return [REPO / name for name in ENTRY_FILES]


def test_every_entry_file_exists() -> None:
    for path in entry_files():
        assert path.is_file(), f"{path.name} is missing"


def test_each_entry_file_holds_one_pointer_to_the_generated_context() -> None:
    for path in entry_files():
        assert violations(path.read_text(encoding="utf-8")) == [], path.name


def test_every_pointer_names_a_file_that_exists() -> None:
    for path in entry_files():
        blocks = BLOCK.findall(path.read_text(encoding="utf-8"))
        targets = [target for block in blocks for target in POINTED.findall(block)]
        assert targets, f"{path.name} points at nothing"
        for target in targets:
            assert (REPO / target).is_file(), f"{path.name} points at {target}"


def test_only_one_ordered_pointer_sized_block_is_allowed() -> None:
    pointer = f"{START}\nGenerated context is in `docs/organvm-context.md`.\n{END}\n"
    assert violations("# Entry\n\n" + pointer) == []

    full = f"{START}\n" + "word " * 200 + f"\n{END}\n"
    assert violations("# Entry\n\n" + full) == [
        "generated block is 200 words; a pointer is at most 60",
    ]
    assert violations(f"# Entry\n\n{START}\nA short note that names no file.\n{END}\n") == [
        "generated block names no docs/*.md file",
    ]
    assert violations("# Entry\n\nNo generated block at all.\n") == [
        "expected one generated-block sentinel pair, found 0 start and 0 end",
    ]
    assert violations(f"# Entry\n\n{START}\nnever closed\n") == [
        "expected one generated-block sentinel pair, found 1 start and 0 end",
    ]
    assert violations("# Entry\n\n" + pointer + "\n" + pointer) == [
        "expected one generated-block sentinel pair, found 2 start and 2 end",
    ]
    assert violations(f"# Entry\n\n{END}\nbackwards\n{START}\n") == [
        "generated-block sentinels out of order",
    ]
