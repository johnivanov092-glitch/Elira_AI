"""Shared text blocks of skills: one source, the same text in every skill that needs it.

A skill marks a block like this, and the text between the marks is a copy of _shared/blocks/<name>.md:

    <!-- shared:windows-ps-any-language -->
    ...text of the block...
    <!-- /shared:windows-ps-any-language -->

The block is edited only in _shared/blocks/<name>.md; then `fill` puts the new text into every skill.
check_skill.py of skill-craft fails while a skill holds an older copy and fills it with --fix-blocks.

  python shared_blocks.py check <SKILL.md or skill folder> ...   exit 1 when a copy differs or a block is missing
  python shared_blocks.py fill  <SKILL.md or skill folder> ...   rewrites the copies from the source
  python shared_blocks.py --selftest
"""
from __future__ import annotations

import re
import sys
import tempfile
from pathlib import Path

MARK = re.compile(r"<!-- shared:([a-z0-9-]+) -->\n(.*?)<!-- /shared:\1 -->", re.S)


def blocks_root(start: Path) -> Path | None:
    """The _shared/blocks folder above a skill (skills/<name>, skills/_games/<name>, data/skills/<name>)."""
    for folder in [start, *start.parents]:
        candidate = folder / "_shared" / "blocks"
        if candidate.is_dir():
            return candidate
    return None


def source(root: Path, name: str) -> str | None:
    path = root / f"{name}.md"
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8").replace("\r\n", "\n").strip() + "\n"


def problems(text: str, root: Path) -> list[str]:
    """Human-readable differences between the blocks in a skill text and their sources."""
    found = []
    for match in MARK.finditer(text.replace("\r\n", "\n")):
        name, copy = match.group(1), match.group(2)
        wanted = source(root, name)
        if wanted is None:
            found.append(f"нет источника общего блока {name}: {root / (name + '.md')}")
        elif copy.strip() + "\n" != wanted:
            found.append(f"блок {name} отличается от источника {root / (name + '.md')}")
    return found


def fill(text: str, root: Path) -> str:
    """The text with every known block replaced by its source; unknown blocks stay as they are."""
    def replace(match: re.Match) -> str:
        wanted = source(root, match.group(1))
        return match.group(0) if wanted is None else f"<!-- shared:{match.group(1)} -->\n{wanted}<!-- /shared:{match.group(1)} -->"
    return MARK.sub(replace, text.replace("\r\n", "\n"))


def _skill_file(arg: str) -> Path:
    path = Path(arg)
    return path / "SKILL.md" if path.is_dir() else path


def selftest() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "skills" / "_shared" / "blocks"
        root.mkdir(parents=True)
        (root / "demo.md").write_text("Правило из источника.\n", encoding="utf-8")
        skill = Path(tmp) / "skills" / "demo-skill"
        skill.mkdir()
        old = "# Навык\n<!-- shared:demo -->\nСтарое правило.\n<!-- /shared:demo -->\nДальше.\n"
        cases = [
            (blocks_root(skill) == root, "блоки находятся над папкой навыка"),
            (problems(old, root) == [f"блок demo отличается от источника {root / 'demo.md'}"], "старая копия замечена"),
            (problems(fill(old, root), root) == [], "после fill расхождений нет"),
            ("Дальше." in fill(old, root) and "Старое правило." not in fill(old, root), "fill меняет только блок"),
            (fill(fill(old, root), root) == fill(old, root), "повторный fill ничего не меняет"),
            (problems("<!-- shared:nope -->\nx\n<!-- /shared:nope -->\n", root)[0].startswith("нет источника"), "нет источника — ошибка"),
            (problems("Текст без блоков.\n", root) == [], "навык без блоков чист"),
        ]
    bad = [label for ok, label in cases if not ok]
    for label in bad:
        print("РАСХОЖДЕНИЕ:", label)
    print(f"самопроверка: {len(cases) - len(bad)} из {len(cases)} верно")
    return 1 if bad else 0


def main(argv: list[str]) -> int:
    if argv[:1] == ["--selftest"]:
        return selftest()
    if len(argv) < 2 or argv[0] not in ("check", "fill"):
        print(__doc__)
        return 2
    status = 0
    for arg in argv[1:]:
        path = _skill_file(arg)
        root = blocks_root(path.parent)
        if root is None or not path.is_file():
            print(f"{path}: нет SKILL.md или папки _shared/blocks выше")
            status = 2
            continue
        text = path.read_text(encoding="utf-8")
        if argv[0] == "fill":
            new = fill(text, root)
            if new != text.replace("\r\n", "\n"):
                path.write_text(new, encoding="utf-8", newline="\n")
                print(f"{path}: блоки обновлены")
            else:
                print(f"{path}: без изменений")
        else:
            found = problems(text, root)
            for line in found:
                print(f"{path}: {line}")
            if not found:
                print(f"{path}: ok")
            status = max(status, 1 if found else 0)
    return status


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main(sys.argv[1:]))
