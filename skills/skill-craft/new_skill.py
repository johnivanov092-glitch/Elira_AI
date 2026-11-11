#!/usr/bin/env python3
"""Заготовка нового навыка Elira: папка, SKILL.md по разделам и скрипт с самопроверкой.

    python new_skill.py <имя> --description "Что делает. Применять, когда … Не для …" [--script файл.py] [--title "Название"]

Папка навыков — та, где лежит skill-craft (или --skills). Существующий навык не трогает.
Похожие по названию навыки печатает: если один из них про ту же работу — дополняй его.
"""
from __future__ import annotations

import argparse
import datetime
import re
import sys
from pathlib import Path

NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")

SKILL = """---
name: {name}
description: "{description}"
metadata:
  title: "{title}"
---

## Когда применять
- <какими словами об этом просит пользователь>

## Запуск
```
python "<папка навыка>/{script}" <что на входе> <куда положить результат>
```

## Результат
<формат: файл, колонки и их порядок, сортировка, что не выводится>

## Проверка
```
python "<папка навыка>/{script}" --selftest
```

## Ограничения
- <чего навык не делает>

## Уроки
- {today}: создан из задачи «<какой>».
"""

SCRIPT = '''#!/usr/bin/env python3
"""<Что делает скрипт: вход, выход, формат>.

    python {script} <вход> <выход>
    python {script} --selftest
"""
import sys


def run(source: str, target: str) -> int:
    raise NotImplementedError("напиши работу навыка")


def same(name: str, got, expected) -> bool:
    """Сравнение в самопроверке: при расхождении печатает, что ожидалось и что получилось."""
    if got == expected:
        return True
    print(f"НЕ СОВПАЛО — {name}\\n  ожидалось: {expected!r}\\n  получилось: {got!r}")
    return False


def selftest() -> int:
    """Маленький встроенный пример с известным ответом: 0 — верно, 1 — нет.

    Каждый случай сравнивай через same(...): молчаливый код 1 не говорит, что именно не так.
    """
    ok = True
    # ok &= same("обычный случай", <что получилось>, <что ожидалось>)
    raise NotImplementedError("напиши самопроверку")
    return 0 if ok else 1


if __name__ == "__main__":
    if sys.argv[1:] == ["--selftest"]:
        sys.exit(selftest())
    if len(sys.argv) != 3:
        print(__doc__, file=sys.stderr)
        sys.exit(2)
    sys.exit(run(sys.argv[1], sys.argv[2]))
'''


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Заготовка нового навыка")
    parser.add_argument("name")
    parser.add_argument("--description", required=True)
    parser.add_argument("--script", default="")
    parser.add_argument("--title", default="")
    parser.add_argument("--skills", default=str(Path(__file__).resolve().parent.parent))
    args = parser.parse_args()
    root = Path(args.skills)
    problems = []
    if len(args.name) > 64 or not NAME.fullmatch(args.name):
        problems.append("имя — строчная латиница, цифры и дефис, до 64 знаков")
    description = " ".join(args.description.split()).replace('"', "'")
    if not 60 <= len(description) <= 320:
        problems.append(f"описание — от 60 до 320 знаков (сейчас {len(description)}): что делает, когда применять, не для чего")
    if args.script and not re.fullmatch(r"[\w.\-]+\.(py|ps1|sh|js)", args.script):
        problems.append("--script — имя файла скрипта, например summary.py")
    folder = root / args.name
    if folder.exists():
        problems.append(f"навык {args.name} уже есть: дополняй его, а не создавай заново")
    if problems:
        print("НЕ СОЗДАНО:\n- " + "\n- ".join(problems))
        return 1
    words = [word for word in args.name.split("-") if len(word) > 3]
    similar = sorted(item.name for item in root.iterdir() if item.is_dir() and not item.name.startswith((".", "_"))
                     and item.name != args.name and any(word in item.name for word in words))
    folder.mkdir(parents=True)
    script = args.script or "run.py"
    (folder / "SKILL.md").write_text(SKILL.format(
        name=args.name, description=description, title=(args.title or args.name).replace('"', "'"), script=script,
        today=datetime.date.today().strftime("%d.%m.%Y")), encoding="utf-8", newline="\n")
    if args.script.endswith(".py"):
        (folder / script).write_text(SCRIPT.replace("{script}", script), encoding="utf-8", newline="\n")
    print(f"Создана заготовка: {folder}")
    print("Дальше: 1) напиши работу и самопроверку в скрипте; 2) замени в SKILL.md все <…> своим текстом; "
          f"3) python \"{Path(__file__).resolve().parent / 'check_skill.py'}\" {args.name}; 4) выполни задачу скриптом навыка.")
    if similar:
        print("Похожие по названию навыки: " + ", ".join(similar) + " — если один из них про ту же работу, удали заготовку и дополни его.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
