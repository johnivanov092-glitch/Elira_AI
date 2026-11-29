"""Mutable desktop control. Captures PNG; image interpretation uses read_image."""
from __future__ import annotations

import argparse
from hashlib import sha256
import importlib.util
import json
import math
import os
from pathlib import Path
import re
from stat import S_ISREG
import sys
import time
from typing import Any


def _send_unicode_text(text: str) -> tuple[int, int]:
    """Type ``text`` on Windows via SendInput(KEYEVENTF_UNICODE): (sent, expected) events.

    pyautogui.write only maps ASCII 32–127 through the layout active at import, so
    Cyrillic was silently dropped (and Latin could come out as «руддщ» under the
    Russian layout) while the tool reported success. Unicode key events bypass the
    layout; Enter/Tab are real virtual keys.
    """
    import ctypes
    from ctypes import wintypes

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                    ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                    ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]

    class _EVENT(ctypes.Union):
        _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT), ("hi", HARDWAREINPUT)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", wintypes.DWORD), ("event", _EVENT)]

    input_keyboard, key_up, unicode_flag = 1, 0x0002, 0x0004
    send = ctypes.windll.user32.SendInput

    def press(vk: int = 0, scan: int = 0, flags: int = 0) -> int:
        pair = (INPUT * 2)()
        for item, extra in zip(pair, (0, key_up)):
            item.type = input_keyboard
            item.event.ki = KEYBDINPUT(vk, scan, flags | extra, 0, 0)
        return int(send(2, pair, ctypes.sizeof(INPUT)))

    sent = expected = 0
    for index, char in enumerate(text):
        if char == "\r" and text[index + 1:index + 2] == "\n":
            continue
        if char in "\r\n":
            expected += 2
            sent += press(vk=0x0D)
        elif char == "\t":
            expected += 2
            sent += press(vk=0x09)
        else:
            encoded = char.encode("utf-16-le")
            for offset in range(0, len(encoded), 2):  # surrogate pairs for non-BMP characters
                expected += 2
                sent += press(scan=int.from_bytes(encoded[offset:offset + 2], "little"), flags=unicode_flag)
        time.sleep(0.005)
    return sent, expected


_VALID_ACTIONS = {
    "screenshot",
    "left_click",
    "right_click",
    "double_click",
    "middle_click",
    "move",
    "type",
    "key",
    "scroll",
}


def _load_pyautogui() -> tuple[Any, str | None]:
    """Import pyautogui on demand; return (module, error). Never raises."""
    try:
        import pyautogui  # type: ignore
        # Move the mouse to a screen corner to abort a runaway loop.
        pyautogui.FAILSAFE = True
        pyautogui.PAUSE = 0.05
        return pyautogui, None
    except Exception as exc:  # pragma: no cover - depends on host display/deps
        return None, str(exc)


def _grab_png() -> tuple[bytes | None, tuple[int, int] | None, str | None]:
    """Capture the primary screen as PNG. Tries pyautogui, then PIL.ImageGrab."""
    import io
    try:
        try:
            import pyautogui  # type: ignore
            img = pyautogui.screenshot()
        except Exception:
            from PIL import ImageGrab  # type: ignore
            img = ImageGrab.grab()
        size = (int(img.width), int(img.height))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue(), size, None
    except Exception as exc:  # pragma: no cover - depends on host display
        return None, None, str(exc)


def _coerce_xy(x: Any, y: Any) -> tuple[int, int] | None:
    try:
        return int(x), int(y)
    except (TypeError, ValueError, OverflowError):
        return None


def _foreground_window() -> dict[str, Any] | None:
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetForegroundWindow.restype = wintypes.HWND
        handle = user32.GetForegroundWindow()
        if not handle:
            return None
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(wintypes.HWND(handle), ctypes.byref(pid))
        title = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(wintypes.HWND(handle), title, len(title))
    except OSError:
        return None
    return {"hwnd": handle, "pid": pid.value, "title": title.value}


def _save_screenshot(target: Path) -> dict[str, Any]:
    png, size, err = _grab_png()
    if png is None:
        return {"ok": False, "error": "capture_failed", "text": f"Could not capture screen: {err}"}
    try:
        target.write_bytes(png)
    except OSError as exc:
        return {"ok": False, "error": "write_failed", "text": str(exc)}
    width, height = size or (0, 0)
    return {"ok": True, "path": str(target), "width": width, "height": height}


def _file_snapshot(path: Path) -> dict[str, Any]:
    try:
        original = path.stat()
        if not S_ISREG(original.st_mode):
            return {"state": "unreadable", "error": "not_a_regular_file"}
        digest = sha256()
        with path.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            if not S_ISREG(opened.st_mode) or not os.path.samestat(original, opened):
                return {"state": "unstable"}
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
            finished = os.fstat(stream.fileno())
        current = path.stat()
        signature = (opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns)
        if any(not os.path.samestat(opened, sample)
               or signature != (sample.st_size, sample.st_mtime_ns, sample.st_ctime_ns)
               for sample in (finished, current)):
            return {"state": "unstable"}
        return {"state": "present", "sha256": digest.hexdigest(), "size": current.st_size}
    except FileNotFoundError:
        return {"state": "missing"}
    except OSError as exc:
        return {"state": "unreadable", "error": str(exc)}


def _observe_saved_file(path: Path, before: dict[str, Any], expected: str, timeout: float) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while True:
        after = _file_snapshot(path)
        before_hash, after_hash = before.get("sha256"), after.get("sha256")
        status = after["state"]
        if after_hash is not None:
            if expected and after_hash != expected:
                status = "checksum_mismatch"
            elif before["state"] == "missing":
                status = "created"
            elif before_hash is not None:
                status = "changed" if before_hash != after_hash else "unchanged"
            else:
                status = "baseline_unavailable"
        verified = status in {"created", "changed"}
        remaining = deadline - time.monotonic()
        if verified or remaining <= 0:
            return {
                "path": str(path), "status": status, "verified": verified,
                "before": before, "after": after,
                **({"sha256": after_hash, "size": after["size"]} if after_hash is not None else {}),
                **({"expected_sha256": expected, "matches_expected": after_hash == expected} if expected else {}),
            }
        time.sleep(min(remaining, 0.1))


def _input_result(
    message: str, target: Path | None, before: dict[str, Any] | None,
    saved_file: dict[str, Any] | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {"ok": True, "input_dispatched": True, "effect_verified": False,
                              "text": f"{message} Результат в приложении ещё не проверен."}
    if saved_file is not None:
        result["saved_file"] = saved_file
        result["effect_verified"] = saved_file["verified"]
        version = f" SHA-256: {saved_file['sha256']}." if "sha256" in saved_file else ""
        result["text"] = f"{message} Файл {saved_file['path']}: {saved_file['status']}.{version}"
    if target is not None:
        observation = _save_screenshot(target)
        observation.update(window_before=before, window_after=_foreground_window())
        result["post_action_observation"] = observation
        if observation["ok"]:
            result["text"] += " Свежий снимок после ввода сохранён. Проверь результат через read_image или vision."
        else:
            result["text"] += f" Снимок после ввода недоступен: {observation['text']}"
    return result


def run_action(
    *,
    action: str = "screenshot",
    x: Any = None,
    y: Any = None,
    text: str = "",
    keys: Any = None,
    amount: int = 3,
    direction: str = "down",
    clicks: int = 1,
    output: str = "",
    observe_output: str = "",
    verify_file: str = "",
    expected_file_sha256: str = "",
    verify_timeout: float = 3.0,
) -> dict[str, Any]:
    """Control the desktop: screenshot (PNG file) + mouse/keyboard.

    Actions: screenshot | left_click | right_click | double_click | middle_click
    | move | type | key | scroll. Coordinates (x, y) are absolute pixels.
    """
    act = (action or "screenshot").strip().lower()
    if act not in _VALID_ACTIONS:
        return {
            "ok": False,
            "error": "unknown_action",
            "text": f"ERROR: unknown action '{action}'. Valid: {', '.join(sorted(_VALID_ACTIONS))}.",
        }

    output_path = output if act == "screenshot" else observe_output
    try:
        target = Path(output_path).expanduser().resolve() if output_path else None
    except (OSError, ValueError, RuntimeError) as exc:
        return {"ok": False, "error": "invalid_output", "text": f"Invalid screenshot path: {exc}"}
    if target is not None and target.suffix.lower() != ".png":
        return {"ok": False, "error": "invalid_output", "text": "Screenshot output must be a PNG file."}
    expected = str(expected_file_sha256).strip().lower()
    file_path = None
    if verify_file or expected:
        try:
            if not verify_file or act == "screenshot":
                raise ValueError("Укажи --verify-file для команды ввода.")
            if expected and not re.fullmatch(r"[0-9a-f]{64}", expected):
                raise ValueError("Ожидаемый SHA-256 должен содержать 64 шестнадцатеричных символа.")
            verify_timeout = float(verify_timeout)
            if not math.isfinite(verify_timeout) or verify_timeout < 0:
                raise ValueError("Время проверки файла должно быть конечным и неотрицательным.")
            file_path = Path(verify_file).expanduser().resolve()
            if file_path == target or (target is not None and target.exists() and file_path.exists()
                                        and target.samefile(file_path)):
                raise ValueError("Файл для проверки и выходной снимок должны быть разными файлами.")
        except (OSError, TypeError, ValueError, RuntimeError) as exc:
            return {"ok": False, "error": "invalid_file_verification", "text": str(exc)}
    if act == "screenshot":
        if target is None:
            return {"ok": False, "error": "output_required", "text": "Screenshot requires --output <file.png>."}
        result = _save_screenshot(target)
        if result["ok"]:
            result["text"] = "Снимок сохранён. Прочитай его через read_image для проверки наблюдаемого состояния."
        return result

    # Every non-screenshot action needs real input control.
    gui, err = _load_pyautogui()
    if gui is None:
        return {
            "ok": False,
            "error": "input_unavailable",
            "text": (
                "ERROR: управление вводом недоступно — не удалось загрузить pyautogui "
                f"({err}). Установи зависимости из requirements.txt в .venv этого навыка."
            ),
        }

    try:
        before = _foreground_window() if target is not None else None
        baseline = _file_snapshot(file_path) if file_path is not None else None

        def input_result(message: str) -> dict[str, Any]:
            observed = (_observe_saved_file(file_path, baseline, expected, verify_timeout)
                        if file_path is not None and baseline is not None else None)
            return _input_result(message, target, before, observed)

        if act in {"left_click", "right_click", "double_click", "middle_click", "move"}:
            xy = _coerce_xy(x, y)
            if xy is None:
                return {"ok": False, "error": "invalid_coordinates", "text": f"ERROR: action '{act}' requires integer x and y."}
            px, py = xy
            if act == "move":
                gui.moveTo(px, py)
                return input_result(f"Курсор перемещён в ({px}, {py}).")
            button = "right" if act == "right_click" else "middle" if act == "middle_click" else "left"
            n = 2 if act == "double_click" else max(1, int(clicks or 1))
            gui.click(x=px, y=py, clicks=n, button=button)
            return input_result(f"Отправлен клик {button}×{n} в ({px}, {py}).")

        if act == "type":
            if not text:
                return {"ok": False, "error": "text_required", "text": "ERROR: action 'type' requires non-empty text."}
            value = str(text)
            if os.name == "nt":
                sent, expected = _send_unicode_text(value)
                if sent < expected:
                    result = _input_result(f"Система приняла {sent} из {expected} событий ввода.",
                                           target if sent else None, before)
                    return {**result, "ok": False, "error": "input_rejected", "input_dispatched": sent > 0,
                            "events_sent": sent, "events_expected": expected}
            elif not value.isascii():
                return {"ok": False, "error": "unsupported_text",
                        "text": "ERROR: ввод не-ASCII текста (кириллица) на этой платформе не поддерживается; "
                                "ничего не введено."}
            else:
                gui.write(value, interval=0.01)
            return input_result(f"Отправлен текст ({len(value)} симв.).")

        if act == "key":
            combo = keys if isinstance(keys, list) else ([keys] if isinstance(keys, str) and keys else [])
            combo = [str(k).strip().lower() for k in combo if str(k).strip()]
            if not combo:
                return {"ok": False, "error": "keys_required", "text": "ERROR: action 'key' requires `keys` (e.g. [\"ctrl\",\"c\"] or [\"enter\"])."}
            if len(combo) == 1:
                gui.press(combo[0])
            else:
                gui.hotkey(*combo)
            return input_result(f"Отправлено нажатие {'+'.join(combo)}.")

        if act == "scroll":
            step = abs(int(amount or 3)) * 100
            dy = -step if str(direction).strip().lower() == "down" else step
            xy = _coerce_xy(x, y)
            if xy is not None:
                gui.moveTo(*xy)
            gui.scroll(dy)
            return input_result(f"Отправлена прокрутка {direction} на {abs(int(amount or 3))} шага.")
    except Exception as exc:  # pragma: no cover - runtime input failure
        return {"ok": False, "error": "action_outcome_unknown", "effect_verified": False,
                "text": f"ERROR: итог действия '{act}' неизвестен: {exc}. Проверь состояние приложения перед повтором."}

    return {"ok": False, "error": "action_not_handled", "text": f"ERROR: action '{act}' not handled."}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=sorted(_VALID_ACTIONS | {"status"}))
    parser.add_argument("--x", type=int)
    parser.add_argument("--y", type=int)
    parser.add_argument("--text", default="")
    parser.add_argument("--keys", nargs="+")
    parser.add_argument("--amount", type=int, default=3)
    parser.add_argument("--direction", choices=("up", "down"), default="down")
    parser.add_argument("--clicks", type=int, default=1)
    parser.add_argument("--output", default="")
    parser.add_argument("--observe-output", default="", help="Save a fresh PNG after sending input.")
    parser.add_argument("--verify-file", default="", help="Observe this exact path before and after input.")
    parser.add_argument("--expected-file-sha256", default="", help="Require this digest for saved-file confirmation.")
    parser.add_argument("--verify-timeout", type=float, default=3.0, help="Seconds to wait for a verified file change.")
    args = parser.parse_args()
    if args.action == "status":
        missing = [name for name in ("pyautogui", "PIL") if importlib.util.find_spec(name) is None]
        result = {"ok": not missing, "missing_modules": missing, "python": sys.executable,
                  "desktop_verified": False, "text": "Проверены зависимости; экран и ввод не проверялись."}
    else:
        result = run_action(**vars(args))
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
