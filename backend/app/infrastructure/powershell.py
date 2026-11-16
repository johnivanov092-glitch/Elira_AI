"""The verdict on a remote PowerShell run, shared by sealed code and the linux-admin skill.

16.11.2026: the Helpnet provider called the mutable skill for this verdict, the live
skill in data/skills was older than the release, and every ssh_run_ps of a PC chat
failed with AttributeError after the command had already run on the PC. Sealed code
does not depend on new names of a mutable skill: the one implementation lives here,
and the skill imports it (keeping its own copy for an older release).
"""
from __future__ import annotations


def powershell_outcome(exit_code: int, has_errors: bool) -> tuple[bool, str]:
    """(ok, note) of a PowerShell script run on a remote Windows PC.

    John 2026-11-10: a PowerShell error with exit code 0 is a failure, not a
    success. Runs 3b7e571e and bd5f22a0 took such results for done work.
    """
    if exit_code != 0 or not has_errors:
        return exit_code == 0, ""
    return False, (
        "exit=0, но в скрипте была ошибка PowerShell: команда упала, а скрипт пошёл дальше. "
        "Результат считается сбоем: сначала разберись с ошибкой выше. Ожидаемую ошибку гаси "
        "-ErrorAction SilentlyContinue; чтобы скрипт останавливался на первой ошибке, начни его "
        "с $ErrorActionPreference='Stop'."
    )
