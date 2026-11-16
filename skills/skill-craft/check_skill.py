#!/usr/bin/env python3
"""Проверка своего навыка перед «готово»: шапка и размеры как у загрузчика каталога, разделы, скрипты, самопроверка, мусор.

    python check_skill.py <имя> [--skills <папка навыков>] [--no-run] [--fix-blocks]
    python check_skill.py --selftest

Печатает «ok» и «ИСПРАВЬ: …» по каждому пункту. Код 0 — навык готов, 1 — есть что исправить, 2 — запуск невозможен.
Общие блоки (текст между <!-- shared:имя --> и <!-- /shared:имя -->) сверяются с _shared/blocks/<имя>.md;
--fix-blocks переписывает их из источника перед проверкой. Сам блок правится только в источнике.
"""
from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
SCRIPTS = {".py", ".ps1", ".sh", ".js", ".bat", ".cmd"}
WORKING = re.compile(r"^_|^tmp|\.tmp$|\.bak$|\.log$|^out[._-]|^result", re.I)
SECTIONS = ("Когда применять", "Запуск", "Проверка", "Уроки")
PLACE = re.compile(r"<папка[ _]навыка>", re.I)
ROOT = re.compile(r"<папка[ _]навыков>", re.I)
TASK_PATHS = re.compile("agent" + r"_workspace|[\\/]Desk" + r"top[\\/]|[\\/]Te" + r"mp[\\/]")   # in pieces: this file is a skill script too


def header(text: str) -> tuple[dict, str, str]:
    text = text.lstrip("﻿").replace("\r\n", "\n")
    if not text.startswith("---\n"):
        return {}, "", "SKILL.md начинается не с шапки `---`"
    head, mark, body = text[4:].partition("\n---\n")
    if not mark:
        return {}, "", "у шапки SKILL.md нет закрывающей строки `---`"
    try:
        import yaml
        data = yaml.safe_load(head)
    except ImportError:
        data = {m.group(1): m.group(2).strip().strip('"\'') for m in re.finditer(r"^(\w[\w-]*):\s*(.*)$", head, re.M)}
    except Exception as exc:
        return {}, "", f"шапка SKILL.md не читается как YAML: {exc}"
    return (data if isinstance(data, dict) else {}), body.strip(), ""


def section(body: str, title: str) -> str:
    match = re.search(r"^#{1,4}\s*(?:\d+\.\s*)?" + re.escape(title) + r"[^\n]*\n(.*?)(?=^#{1,4}\s|\Z)", body, re.M | re.S | re.I)
    return match.group(1) if match else ""


def shared_blocks(folder: Path):
    """The _shared/shared_blocks.py module above the skill folder, or None."""
    for base in [folder, *folder.parents]:
        module = base / "_shared" / "shared_blocks.py"
        if module.is_file():
            spec = importlib.util.spec_from_file_location("shared_blocks", module)
            loaded = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(loaded)
            return loaded
    return None


def check(folder: Path, run: bool = True) -> list[tuple[bool, str]]:
    name = folder.name
    out: list[tuple[bool, str]] = []
    out.append((len(name) <= 64 and bool(NAME.fullmatch(name)), "имя папки — строчная латиница, цифры и дефис"))
    path = folder / "SKILL.md"
    if not path.is_file():
        return out + [(False, "нет файла SKILL.md")]
    data, body, problem = header(path.read_bytes().decode("utf-8", "replace"))
    if problem:
        return out + [(False, problem)]
    out.append((data.get("name") == name, f"name в шапке совпадает с папкой ({data.get('name')!r} и {name!r})"))
    description = data.get("description")
    description = description.strip() if isinstance(description, str) else ""
    out.append((1 <= len(description) <= 320, f"описание от 1 до 320 знаков (сейчас {len(description)})"))
    out.append((len(description) >= 60, "описание говорит, что делает навык и когда его применять (не короче 60 знаков)"))
    out.append((1 <= len(body) <= 16000, f"текст инструкции до 16000 знаков (сейчас {len(body)})"))
    out.append(("<" + "…" not in body and not re.search(r"<(какой|что на входе|куда положить|формат:|чего навык|какими словами)", body),
                "в SKILL.md не осталось пустых мест заготовки <…>"))
    if "<!-- shared:" in body:
        blocks = shared_blocks(folder)
        root = blocks.blocks_root(folder) if blocks else None
        if blocks is None or root is None:
            out.append((False, "общие блоки: нет _shared/shared_blocks.py или _shared/blocks над папкой навыка"))
        else:
            found = blocks.problems(body, root)
            out.append((not found, "общие блоки совпадают с источником" + ("" if not found else
                        ": " + "; ".join(found) + " — запусти с --fix-blocks, сам блок правь в источнике")))
    files = [p for p in folder.rglob("*") if p.is_file() and "__pycache__" not in p.parts and ".venv" not in p.parts and ".git" not in p.parts]
    scripts = [p for p in files if p.suffix.lower() in SCRIPTS]
    for title in SECTIONS:
        if title in ("Запуск", "Проверка") and not scripts:
            continue
        out.append((bool(section(body, title).strip()), f"есть раздел «{title}» с содержанием"))
    for script in scripts:
        out.append((script.name in body, f"SKILL.md называет скрипт {script.relative_to(folder).as_posix()}"))
        text = script.read_bytes().decode("utf-8", "replace")
        out.append((not TASK_PATHS.search(text),
                    f"в {script.name} нет зашитых путей задачи (папка чата, рабочий стол, Temp)"))
    working = [p.relative_to(folder).as_posix() for p in files if WORKING.search(p.name) and p.name != "SKILL.md"]
    out.append((not working, "в папке навыка нет рабочих и временных файлов" + (": " + ", ".join(working) if working else "")))
    if scripts and run:
        command = next((line.strip() for line in section(body, "Проверка").splitlines()
                        if line.strip() and not line.strip().startswith(("```", "#", "-", "<"))
                        and re.search(r"python|powershell|pwsh|node|\.ps1|\.py", line)), "")
        if not command:
            out.append((False, "в разделе «Проверка» есть команда самопроверки (например, python \"<папка навыка>/файл.py\" --selftest)"))
        else:
            real = ROOT.sub(lambda _: str(folder.parent), PLACE.sub(lambda _: str(folder), command))
            try:
                with tempfile.TemporaryDirectory() as scratch:
                    done = subprocess.run(real, shell=True, cwd=scratch, capture_output=True, timeout=180,
                                          env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"})
                tail = (done.stdout + done.stderr).decode("utf-8", "replace").strip()[-300:]
                out.append((done.returncode == 0, f"самопроверка проходит: `{command}` (код {done.returncode})"
                            + ("" if done.returncode == 0 else f" — {tail}")))
            except subprocess.TimeoutExpired:
                out.append((False, f"самопроверка укладывается в 3 минуты: `{command}`"))
    return out


def selftest() -> int:
    with tempfile.TemporaryDirectory() as scratch:
        good = Path(scratch) / "demo-skill"
        good.mkdir()
        (good / "demo.py").write_text("import sys\nsys.exit(0 if sys.argv[1:] == ['--selftest'] else 2)\n", encoding="utf-8")
        text = ("---\nname: demo-skill\ndescription: \"Учебный навык для самопроверки проверяющего скрипта. Применять, когда нужна "
                "проверка check_skill.\"\n---\n\n## Когда применять\n- для проверки\n\n## Запуск\n```\npython \"<папка навыка>/demo.py\" a b\n```\n\n"
                "## Проверка\n```\npython \"<папка навыка>/demo.py\" --selftest\n```\n\n## Уроки\n- 01.01.2026: создан.\n")
        (good / "SKILL.md").write_text(text, encoding="utf-8")
        clean = all(ok for ok, _ in check(good))
        (good / "_work.json").write_text("{}", encoding="utf-8")
        (good / "SKILL.md").write_text(text.replace("## Уроки\n- 01.01.2026: создан.\n", "").replace("demo-skill\n", "other\n", 1), encoding="utf-8")
        found = [message for ok, message in check(good) if not ok]
        caught = len(found) == 3 and any("Уроки" in m for m in found) and any("рабочих" in m for m in found) and any("name" in m for m in found)
        module = Path(__file__).resolve().parent.parent / "_shared" / "shared_blocks.py"
        blocks_ok = True
        if module.is_file():
            shared = Path(scratch) / "_shared"
            (shared / "blocks").mkdir(parents=True)
            (shared / "shared_blocks.py").write_bytes(module.read_bytes())
            (shared / "blocks" / "demo.md").write_text("Правило из источника.\n", encoding="utf-8")
            (good / "_work.json").unlink()
            stale = text.replace("## Уроки\n", "<!-- shared:demo -->\nСтарое правило.\n<!-- /shared:demo -->\n\n## Уроки\n")
            (good / "SKILL.md").write_text(stale, encoding="utf-8")
            stale_found = [m for ok, m in check(good, run=False) if not ok]
            (good / "SKILL.md").write_text(stale.replace("Старое правило.", "Правило из источника."), encoding="utf-8")
            fresh_found = [m for ok, m in check(good, run=False) if not ok]
            blocks_ok = len(stale_found) == 1 and "общие блоки" in stale_found[0] and not fresh_found
    print("selftest:", "ok" if clean and caught and blocks_ok else f"FAIL clean={clean} found={found} blocks={blocks_ok}")
    return 0 if clean and caught and blocks_ok else 1


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    arguments = sys.argv[1:]
    if arguments == ["--selftest"]:
        return selftest()
    run = "--no-run" not in arguments
    fix_blocks = "--fix-blocks" in arguments
    arguments = [value for value in arguments if value not in ("--no-run", "--fix-blocks")]
    root = Path(__file__).resolve().parent.parent
    if "--skills" in arguments:
        index = arguments.index("--skills")
        root = Path(arguments[index + 1])
        del arguments[index:index + 2]
    if len(arguments) != 1:
        print(__doc__)
        return 2
    folder = (root / arguments[0]).resolve()
    if not folder.is_dir():
        print(f"Нет папки навыка: {folder}")
        return 2
    if fix_blocks:
        blocks = shared_blocks(folder)
        root = blocks.blocks_root(folder) if blocks else None
        skill_file = folder / "SKILL.md"
        if blocks is None or root is None or not skill_file.is_file():
            print("Общие блоки обновить нельзя: нет SKILL.md, _shared/shared_blocks.py или _shared/blocks")
            return 2
        text = skill_file.read_text(encoding="utf-8")
        new = blocks.fill(text, root)
        if new != text.replace("\r\n", "\n"):
            skill_file.write_text(new, encoding="utf-8", newline="\n")
            print("общие блоки обновлены из источника")
    results = check(folder, run)
    for ok, message in results:
        print(("ok       " if ok else "ИСПРАВЬ: ") + message)
    bad = sum(1 for ok, _ in results if not ok)
    print(f"ИТОГ: навык {folder.name} готов" if not bad else f"ИТОГ: исправь {bad} и запусти проверку снова")
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
