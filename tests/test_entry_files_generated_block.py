"""The entry files keep at most a pointer to the generated ORGANVM context.

Every agent session loads `CLAUDE.md`, `AGENTS.md` or `GEMINI.md` whole. The generator wrote a block
of 1,430 words between its sentinels into each; the copy here was last refreshed 2026-04-14 and was
still loaded on every session on 2026-12-29, when it moved to `docs/organvm-context.md`. Only a
pointer stays, so a generator run that writes the full block back fails here.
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
    """Why `text` may not be an entry file: only a pointer-sized generated block is allowed."""
    problems = []
    if text.count(START) != text.count(END):
        problems.append("unbalanced generated-block sentinels")
    blocks = BLOCK.findall(text)
    if len(blocks) != text.count(START):
        problems.append("generated-block sentinels out of order")
    for block in blocks:
        words = len(block.split())
        if words > POINTER_MAX_WORDS:
            problems.append(f"generated block is {words} words; a pointer is at most 60")
    return problems


def entry_files() -> list[Path]:
    return [REPO / name for name in ENTRY_FILES if (REPO / name).is_file()]


def test_entry_files_hold_at_most_a_pointer_to_the_generated_context() -> None:
    assert entry_files()
    for path in entry_files():
        assert violations(path.read_text(encoding="utf-8")) == [], path.name


def test_every_pointer_names_a_file_that_exists() -> None:
    pointed = [
        (path.name, target)
        for path in entry_files()
        for block in BLOCK.findall(path.read_text(encoding="utf-8"))
        for target in POINTED.findall(block)
    ]
    assert pointed
    for name, target in pointed:
        assert (REPO / target).is_file(), f"{name} points at {target}"


def test_a_full_block_is_refused_and_a_pointer_is_allowed() -> None:
    full = f"{START}\n" + "word " * 200 + f"\n{END}\n"
    assert violations("# Entry\n\n" + full) == [
        "generated block is 200 words; a pointer is at most 60",
    ]
    assert violations(f"# Entry\n\n{START}\nnever closed\n") != []
    assert violations(f"# Entry\n\n{END}\nbackwards\n{START}\n") != []
    pointer = f"{START}\nGenerated context is in `docs/organvm-context.md`.\n{END}\n"
    assert violations("# Entry\n\n" + pointer) == []
    assert violations("# Entry\n\nNo generated block at all.\n") == []
