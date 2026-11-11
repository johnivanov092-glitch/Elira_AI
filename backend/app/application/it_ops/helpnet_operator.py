"""Operator controls over the existing enrollment coordinator and per-device files."""
from __future__ import annotations

import hashlib
from itertools import islice
import json
import logging
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import unicodedata
import uuid

from app.application.it_ops import helpnet_directory, helpnet_maintenance as factory
from app.core.data_files import data_subdir
from app.infrastructure.it_ops import support

_REQUEST = re.compile(r"[a-f0-9]{32}\Z")
_DEVICE = re.compile(r"client-[a-f0-9]{24}\Z")
_COORDINATOR = "scripts/add-helpnet-client.py"
_JOBS = "secrets/wireguard/enrollment/jobs"
_GUARD = threading.RLock()
logger = logging.getLogger(__name__)
_ACTIVE: dict[str, threading.Thread] = {}
_STATUSES = {"running", "complete", "failed", "unconfirmed"}
_EXTENSIONS = frozenset({".txt", ".md", ".log", ".json", ".csv", ".tsv", ".pdf", ".docx", ".xlsx", ".pptx",
                         ".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".html", ".htm", ".zip", ".ps1", ".cmd", ".bat"})
_PRIVATE_NAMES = re.compile(r"(?:^|[-_.])(?:secrets?|credentials?|passwords?|private|tokens?|grants?|tickets?|raw)(?:[-_.]|$)", re.I)
_MAX_FILES = 256
_MAX_FILE = 256 * 1024 * 1024
_STAGES = frozenset({"Проверка файлов и защищённого хранилища", "Регистрация персонального доступа на сервере",
                     "Настройка адресного допуска регистратора", "Сборка и проверка персонального установщика",
                     "Сохранение пакета и обновление списка клиентов"})
_PUBLIC_ERRORS = frozenset({
    "Тип компьютера отличается от незавершённой выдачи. Повторите прежнее задание; ключи и адрес не изменены.",
    "Прежний допуск отозван; нужна явная новая выдача после полного отзыва.",
    "Действующая выдача не отозвана. Повторите без режима новой генерации.",
    "Новая выдача возможна только после подтверждённого полного отзыва прежней.",
    "Прежнее подключение ещё активно; новая выдача не выполняется.",
    "Локальный список ещё содержит прежний ПК; завершите его отзыв.",
    "Исходники или настройки незавершённой выдачи изменились. Требуется проверка специалиста; прежний intent сохранён.",
    "Регистрация Элиры не настроена; пакет нового ПК не будет выдан.",
    "Ранее выданный ZIP изменён или отсутствует; требуется проверка специалистом.",
    "Ключ прежней операции отсутствует; новый ключ автоматически не создаётся",
    "Ключ не соответствует прежней операции",
})


def _label(value: str) -> str:
    name = unicodedata.normalize("NFC", value).strip()
    if (not 1 <= len(name) <= 64 or any(ord(char) < 32 or ord(char) == 127 or char in '<>:"/\\|?*' for char in name)
            or name.endswith((".", " ")) or re.fullmatch(r"(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?", name, re.I)):
        raise support.Rejected(422, "Название: 1–64 символа без служебных символов Windows и точки в конце.")
    return name


def _known(device: str) -> dict:
    if not _DEVICE.fullmatch(device):
        raise support.Rejected(422, "Некорректный ПК Helpnet.")
    with support._connection() as connection:
        row = connection.execute("SELECT id,label FROM devices WHERE id=?", (device,)).fetchone()
    if row:
        return dict(row)
    binding = factory.inventory().get(device)
    if not binding:
        raise support.Rejected(404, "ПК Helpnet не найден.")
    return {"id": device, "label": binding["label"]}


def _operation(root: Path, name: str) -> dict | None:
    relative = "secrets/wireguard/enrollment/" + hashlib.sha256(name.casefold().encode("utf-8")).hexdigest() + ".json"
    path = factory._plain(root, relative, exists=False)
    if not path.exists():
        return None
    value = factory._json(root, relative, 128 * 1024)
    if (not isinstance(value, dict) or value.get("name") != name or not isinstance(value.get("id"), str)
            or not re.fullmatch(r"[a-f0-9]{24}", value["id"])):
        raise support.Rejected(409, "Сохранённая выдача не соответствует этому названию ПК.")
    return value


def _operation_digest(root: Path, name: str) -> str | None:
    relative = "secrets/wireguard/enrollment/" + hashlib.sha256(name.casefold().encode("utf-8")).hexdigest() + ".json"
    path = factory._plain(root, relative, exists=False)
    return factory._sha(path) if path.exists() else None


def _job_paths(root: Path, request_id: str):
    if not _REQUEST.fullmatch(request_id):
        raise support.Rejected(422, "Некорректный идентификатор выдачи.")
    return tuple(factory._plain(root, f"{_JOBS}/{request_id}.{suffix}.json", exists=False)
                 for suffix in ("operator", "request", "result"))


def _save(path: Path, value: dict, *, exclusive=False) -> None:
    data = (json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    temporary = path if exclusive else path.with_name(path.name + "." + uuid.uuid4().hex + ".new")
    try:
        with temporary.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if not exclusive:
            os.replace(temporary, path)
    finally:
        if not exclusive:
            temporary.unlink(missing_ok=True)


def _read_job(root: Path, request_id: str) -> dict:
    descriptor, _, _ = _job_paths(root, request_id)
    if not descriptor.exists():
        raise support.Rejected(404, "Выдача пакета не найдена.")
    value = factory._json(root, descriptor.relative_to(root).as_posix(), 32768)
    required = {"version", "request_id", "name", "target_family", "new_generation", "device", "created", "status"}
    if (not isinstance(value, dict) or set(value) - (required | {"finished", "exit_code", "child", "launcher", "recovered_interruption", "before_operation_sha256"}) or not required <= set(value)
            or type(value.get("version")) is not int or value["version"] != 1 or value.get("request_id") != request_id
            or not isinstance(value.get("status"), str) or value["status"] not in _STATUSES
            or not isinstance(value.get("target_family"), str) or value["target_family"] not in {"workstation", "server"}
            or type(value.get("new_generation")) is not bool or type(value.get("created")) not in {int, float}
            or not math.isfinite(value["created"]) or value["created"] <= 0
            or not isinstance(value.get("name"), str) or _label(value["name"]) != value["name"]
            or value["device"] is not None and (not isinstance(value["device"], str) or not _DEVICE.fullmatch(value["device"]))):
        raise support.Rejected(503, "Долговечное состояние выдачи повреждено; повтор не запущен.")
    for field in ("child", "launcher"):
        child = value.get(field)
        if child is not None and (not isinstance(child, dict) or set(child) != {"pid", "started_100ns"}
                                  or type(child["pid"]) is not int or not 0 < child["pid"] <= 0xFFFFFFFF
                                  or type(child["started_100ns"]) is not int or child["started_100ns"] <= 0):
            raise support.Rejected(503, "Личность исполнителя выдачи не подтверждена.")
    before = value.get("before_operation_sha256")
    if before is not None and (not isinstance(before, str) or not factory._SHA.fullmatch(before)):
        raise support.Rejected(503, "Исходная квитанция выдачи не подтверждена.")
    return value


def _package_operation(root: Path, name: str, device: str, *, history=False) -> dict | None:
    operation = _operation(root, name)
    if history and (not operation or "client-" + operation["id"] != device):
        index = hashlib.sha256(name.casefold().encode("utf-8")).hexdigest()
        relative = f"secrets/wireguard/enrollment/history/{index}-{device.removeprefix('client-')}.json"
        if not factory._plain(root, relative, exists=False).exists():
            return None
        operation = factory._json(root, relative, 128 * 1024)
        if not isinstance(operation, dict) or operation.get("name") != name or operation.get("id") != device.removeprefix("client-"):
            raise support.Rejected(409, "Архив выдачи не соответствует выбранному ПК.")
    return operation


def _full_package(root: Path, name: str, device: str, *, history=False) -> Path | None:
    operation = _package_operation(root, name, device, history=history)
    if not operation or operation.get("completed") is not True or "client-" + operation["id"] != device:
        return None
    revision, expected = operation.get("package_revision"), operation.get("archive_sha256")
    if type(revision) is not int or not 1 <= revision <= 999 or not isinstance(expected, str) or not factory._SHA.fullmatch(expected):
        raise support.Rejected(409, "Полный пакет не закреплён в журнале фабрики.")
    relative = f"secrets/wireguard/packages/Helpnet-{name}-r{revision}-Windows-x64.zip"
    path = factory._plain(root, relative)
    archived = operation.get("archive")
    if (not isinstance(archived, str) or Path(archived).absolute() != path.absolute() or not path.is_file()
            or not 0 < path.stat().st_size <= _MAX_FILE or factory._sha(path) != expected):
        raise support.Rejected(409, "Полный пакет изменён или отсутствует.")
    return path


def _completed_artifact(root: Path, saved: dict, result: dict, *, history=False) -> tuple[str, Path]:
    peer = result.get("peer")
    if (result.get("status") != "complete" or result.get("name") != saved["name"] or not isinstance(peer, str)
            or not _DEVICE.fullmatch(peer) or result.get("support_ready") is not True
            or result.get("published") is not True or result.get("target_family") != saved["target_family"]):
        raise support.Rejected(503, "Фабрика не подтвердила полный пакет.")
    operation = _package_operation(root, saved["name"], peer, history=history)
    if (not operation or operation.get("stage") != "Готово" or "elira_pending" in operation or operation.get("last_error")):
        raise support.Rejected(409, "Фабрика не завершила выбранную ревизию пакета.")
    if saved["device"]:
        if (not saved["new_generation"] and peer != saved["device"] or saved["new_generation"]
                and (not operation or operation.get("previous_id") != saved["device"].removeprefix("client-"))):
            raise support.Rejected(409, "Результат выдачи относится к другому поколению ПК.")
    path = _full_package(root, saved["name"], peer, history=history)
    if path is None or result.get("archive") != str(path):
        raise support.Rejected(409, "Готовый пакет не совпал с журналом фабрики.")
    return peer, path


def _completion(root: Path, saved: dict, result: dict) -> tuple[str, Path]:
    peer, path = _completed_artifact(root, saved, result)
    factory._binding(peer)  # Historical completion never reauthorizes this download.
    return peer, path


def _retired_complete_attempt(root: Path, saved: dict) -> bool:
    """Only explicit next-generation admission, never a status rewrite or download grant."""
    finished = saved.get("finished")
    if (saved["status"] != "complete" or type(saved.get("exit_code")) is not int or saved["exit_code"] != 0
            or type(finished) not in {int, float} or not math.isfinite(finished)
            or not saved["created"] <= finished <= time.time() + 60):
        return False
    worker = _ACTIVE.get(saved["request_id"])
    if worker and worker.is_alive():
        return False
    try:
        _, request, _ = _job_paths(root, saved["request_id"])
        expected = {key: saved[key] for key in ("name", "target_family", "new_generation")}
        if factory._json(root, request.relative_to(root).as_posix(), 4096) != expected:
            return False
        result = _result(root, saved["request_id"])
        if result is None:
            return False
        peer, _ = _completed_artifact(root, saved, result, history=True)
        state = support.enrollment_state(peer)
        if state.get("state") != "revoked" or state.get("vpn_removal") != "confirmed":
            return False
        _assert_factory_idle(root, saved)  # Exact child identity plus fixed coordinator/descendant process gate.
    except support.Rejected:
        return False
    return True


def _result(root: Path, request_id: str) -> dict | None:
    _, _, path = _job_paths(root, request_id)
    if not path.exists():
        return None
    value = factory._json(root, path.relative_to(root).as_posix(), 16384)
    if not isinstance(value, dict) or not isinstance(value.get("status"), str) or value["status"] not in {"running", "complete"}:
        raise support.Rejected(503, "Ответ фабрики не подтверждён.")
    return value


def package_status(request_id: str) -> dict:
    root = factory._root()
    saved = _read_job(root, request_id)
    status = saved["status"]
    result = _result(root, request_id)
    public = {key: saved[key] for key in ("request_id", "name", "target_family")}
    if saved["device"]:
        public["device"] = saved["device"]
    if result and result.get("status") == "complete":
        try:
            device, _ = _completion(root, saved, result)
            return {**public, "status": "complete", "message": "Полный пакет готов. Установка на ПК ещё не проверена.", "device": device,
                    "download_url": f"/api/helpnet/factory/packages/{request_id}/download"}
        except support.Rejected:
            if _retired_complete_attempt(root, saved):
                return {**public, "device": result["peer"], "status": "unconfirmed", "retired_complete": True,
                        "message": "Полный пакет был выпущен; прежний ПК полностью отозван. Для нового подключения явно выберите новое поколение."}
            return {**public, "status": "unconfirmed", "message": "Готовый пакет или его действующий допуск не прошёл сверку. Скачивание заблокировано."}
    with _GUARD:
        live = request_id in _ACTIVE and _ACTIVE[request_id].is_alive()
    if status == "running" and not live:
        status = "unconfirmed"
    messages = {"running": "Фабрика готовит полный пакет. Дождитесь результата.",
                "complete": "Результат фабрики не прошёл сверку; повтор не запущен.",
                "failed": "Фабрика завершилась ошибкой. Можно явно повторить выдачу с тем же названием и типом ПК.",
                "unconfirmed": "Исход выдачи пока неизвестен. Повтор не запущен; обновите состояние."}
    message = messages[status]
    if (status == "running" and result and result.get("name") == saved["name"]
            and isinstance(result.get("message"), str) and result["message"] in _STAGES):
        message = result["message"] + "."
    if status == "failed":
        operation = _operation(root, saved["name"])
        error = operation.get("last_error") if operation else None
        if isinstance(error, str) and error in _PUBLIC_ERRORS:
            message = error
    return {**public, "status": "unconfirmed" if status == "complete" else status, "message": message}


def package_file(request_id: str) -> Path:
    state = package_status(request_id)
    if state["status"] != "complete":
        raise support.Rejected(409, "Полный пакет ещё не подтверждён.")
    root = factory._root()
    saved = _read_job(root, request_id)
    _, path = _completion(root, saved, _result(root, request_id) or {})
    return path


def _host() -> None:
    if os.name != "nt" or os.getenv("COMPUTERNAME", "").upper() != "HOME-PC01":
        raise support.Rejected(503, "Фабрика доступна на рабочем месте оператора Helpnet.")


def _process_stamp(pid: int) -> int:
    """Windows process creation identity; 0 means an authoritatively absent PID."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE, *(ctypes.POINTER(wintypes.FILETIME),) * 4]
    kernel.GetProcessTimes.restype = wintypes.BOOL
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.OpenProcess(0x1000 | 0x00100000, False, pid)
    if not handle:
        if ctypes.get_last_error() == 87:  # ERROR_INVALID_PARAMETER: this PID does not exist.
            return 0
        raise support.Rejected(409, "Состояние исполнителя фабрики недоступно; повтор не запущен.")
    try:
        waited = kernel.WaitForSingleObject(handle, 0)
        if waited == 0:
            return 0  # The process object can outlive its already terminated process.
        if waited != 258:
            raise support.Rejected(409, "Живость исполнителя не подтверждена; повтор не запущен.")
        created, exited, kernel_time, user_time = (wintypes.FILETIME() for _ in range(4))
        if not kernel.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(kernel_time), ctypes.byref(user_time)):
            raise support.Rejected(409, "Время запуска исполнителя не подтверждено; повтор не запущен.")
        return (created.dwHighDateTime << 32) | created.dwLowDateTime
    finally:
        kernel.CloseHandle(handle)


def _assert_factory_idle(root: Path, saved: dict) -> None:
    child = saved.get("child")
    if child and _process_stamp(child["pid"]) == child["started_100ns"]:
        raise support.Rejected(409, "Исполнитель прежней выдачи ещё существует. Повтор не запущен.")
    # The existing finalizer uses the same strict, read-only interpreter/command-line gate.
    # Include fixed coordinator children so a crashed Python parent cannot hide an orphaned action.
    command = (
        "$ErrorActionPreference='Stop'; foreach($item in @(Get-CimInstance Win32_Process -ErrorAction Stop)){"
        "if($item.ProcessId -eq $PID){continue}; "
        "if($item.Name -match '^(python(?:w|[0-9]+(?:[.][0-9]+)*)?|powershell|pwsh)[.]exe$' -and "
        "[string]::IsNullOrWhiteSpace([string]$item.CommandLine)){throw 'Factory process state unknown'}; "
        "if($item.CommandLine -match '(add-helpnet-client|build-vpn-client|build-endpoint-update|revoke-elira-peer|"
        "finalize-maintenance-registration|helpnet-enroll-server)[.]py|"
        "(publish-client-package|publish-client-directory|Set-HelpnetRegistrarPeer|check-enrollment-storage|configure-rustdesk-vpn)[.]ps1')"
        "{throw 'Factory process still active'}; "
    )
    if child:
        command += (f"if($item.ParentProcessId -eq {child['pid']} -and "
                    f"$item.CreationDate.ToUniversalTime().ToFileTimeUtc() -ge ([long]{child['started_100ns']}-10))"
                    "{throw 'Factory child still active'}; ")
    command += "}; 'IDLE'"
    executable = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    try:
        result = subprocess.run([str(executable), "-NoProfile", "-NonInteractive", "-Command", command],
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=20,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode or result.stdout.strip() != b"IDLE":
            raise support.Rejected(409, "Фабрика или её дочерние процессы ещё работают либо недоступны для проверки. Повтор не запущен.")
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise support.Rejected(409, "Не удалось доказать завершение прежней выдачи. Повтор не запущен.") from exc


def recover_package(request_id: str) -> dict:
    _host()
    root = factory._root()
    factory._sources(root)
    try:
        with _GUARD, helpnet_directory._enrollment_lock(root):
            saved = _read_job(root, request_id)
            current = package_status(request_id)
            if current["status"] in {"complete", "failed"} or current.get("retired_complete") is True:
                return current
            worker = _ACTIVE.get(request_id)
            if worker and worker.is_alive():
                raise support.Rejected(409, "Выдача выполняется. Проверка прерванной выдачи пока не нужна.")
            launcher = saved.get("launcher")
            if (saved["status"] == "running" and not saved.get("child") and launcher
                    and _process_stamp(launcher["pid"]) == launcher["started_100ns"]):
                raise support.Rejected(409, "Оператор ещё запускает или наблюдает эту выдачу. Повтор не запущен.")
            _assert_factory_idle(root, saved)
            operation = _operation(root, saved["name"])
            descriptor, _, result_path = _job_paths(root, request_id)
            completed = (operation and operation.get("completed") is True and operation.get("target_family") == saved["target_family"]
                         and operation.get("stage") == "Готово" and "elira_pending" not in operation and not operation.get("last_error")
                         and _operation_digest(root, saved["name"]) != saved.get("before_operation_sha256"))
            if completed:
                device = "client-" + operation["id"]
                path = _full_package(root, saved["name"], device)
                result = {"status": "complete", "name": saved["name"], "peer": device, "archive": str(path),
                          "published": operation.get("published") is True, "support_ready": True, "target_family": saved["target_family"]}
                try:
                    _completion(root, saved, result)
                except support.Rejected:
                    completed = False
            if completed:
                _save(result_path, result)
                _save(descriptor, {**saved, "status": "complete", "finished": time.time(), "exit_code": None,
                                   "recovered_interruption": True})
            else:
                _save(descriptor, {**saved, "status": "failed", "finished": time.time(), "exit_code": None,
                                   "recovered_interruption": True})
    except OSError as exc:
        raise support.Rejected(409, "Фабрика занята либо её завершение не подтверждено. Повтор не запущен.") from exc
    return package_status(request_id)


def _worker(root: Path, saved: dict) -> None:
    request_id = saved["request_id"]
    descriptor, request, result = _job_paths(root, request_id)
    outcome = "unconfirmed"
    exit_code = None
    launched = False
    try:
        factory._sources(root)
        # The coordinator owns the existing enrollment lock and all key/gateway operations.
        # Its stdout/stderr are deliberately not copied to public state or application logs.
        process = subprocess.Popen([sys.executable, "-X", "utf8", str(factory._plain(root, _COORDINATOR)),
                                    "--request", str(request), "--result", str(result)],
                                   cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        launched = True
        try:
            stamp = _process_stamp(process.pid)
            if stamp:
                saved = {**saved, "child": {"pid": process.pid, "started_100ns": stamp}}
                _save(descriptor, saved)
        except (support.Rejected, AttributeError):
            pass  # The retained process handle still establishes this attempt's real exit.
        deadline = time.monotonic() + 1800
        while time.monotonic() < deadline:
            try:
                exit_code = process.wait(timeout=15)
                break
            except subprocess.TimeoutExpired:
                continue
        # Timeout does not kill an unknown installer/coordinator or release its lock for a replay.
        if exit_code is not None:
            outcome = "complete" if exit_code == 0 else "failed"
    except Exception:
        outcome = "unconfirmed" if launched else "failed"
        logger.warning("Helpnet factory request %s ended with %s", request_id, outcome)
    finally:
        with _GUARD:
            try:
                _save(descriptor, {**saved, "status": outcome, "finished": time.time(), "exit_code": exit_code})
            except OSError:
                logger.warning("Helpnet factory request %s could not persist its terminal state", request_id)
            finally:
                _ACTIVE.pop(request_id, None)


_RETIRED_NAME = "ПК с таким названием уже был подключён и полностью отозван. Для нового подключения отметьте «Новая выдача после полного отзыва»."


def _result_peer(root: Path, saved: dict) -> str | None:
    """The PC a finished issuance produced, or None while that is not known."""
    try:
        result = _result(root, saved["request_id"])
    except support.Rejected:
        return None
    peer = result.get("peer") if result and result.get("status") == "complete" else None
    return peer if isinstance(peer, str) and _DEVICE.fullmatch(peer) else None


def _superseded_history(root: Path, saved: dict, current_device: str | None) -> bool:
    """A finished issuance of an earlier, fully revoked generation decides nothing about its successor.

    Found on the Lab 11.11.2026: once the PC was added again, the old record stopped passing the completion
    check (the factory archives it with another stage) and blocked every later package for that name.
    """
    if saved["status"] != "complete":
        return False
    worker = _ACTIVE.get(saved["request_id"])
    if worker and worker.is_alive():
        return False
    peer = _result_peer(root, saved)
    if not peer or peer == current_device:
        return False
    state = support.enrollment_state(peer)
    if state.get("state") != "revoked" or state.get("vpn_removal") != "confirmed":
        return False
    try:
        _assert_factory_idle(root, saved)  # The same exact-child and factory-process gate as for a retired latest generation.
    except support.Rejected:
        return False
    return True


def issue_package(request_id: str, name: str | None, target_family: str, new_generation: bool, *, device: str | None = None) -> dict:
    _host()
    if not _REQUEST.fullmatch(request_id) or target_family not in {"workstation", "server"} or type(new_generation) is not bool:
        raise support.Rejected(422, "Некорректное задание фабрики.")
    if device:
        bound = _known(device)
        name = bound["label"]
    if not isinstance(name, str):
        raise support.Rejected(422, "Укажите название нового ПК.")
    name = _label(name)
    root = factory._root()
    descriptor, request, _ = _job_paths(root, request_id)
    if not descriptor.parent.is_dir():
        raise support.Rejected(503, "Защищённая папка заданий фабрики недоступна.")
    intent = {"version": 1, "request_id": request_id, "name": name, "target_family": target_family,
              "new_generation": new_generation, "device": device}
    if descriptor.exists():
        saved = _read_job(root, request_id)
        if any(saved[key] != value for key, value in intent.items()):
            raise support.Rejected(409, "Этот идентификатор уже относится к другой выдаче.")
        return package_status(request_id)  # Status reads never need the coordinator's currently held lock.
    factory._sources(root)
    try:
        with _GUARD, helpnet_directory._enrollment_lock(root):
            if descriptor.exists():
                saved = _read_job(root, request_id)
                if any(saved[key] != value for key, value in intent.items()):
                    raise support.Rejected(409, "Этот идентификатор уже относится к другой выдаче.")
                return package_status(request_id)
            # A new request never replays an unknown previous coordinator for the same PC/name.
            jobs = list(islice(descriptor.parent.glob("*.operator.json"), 2001))
            if len(jobs) > 2000:
                raise support.Rejected(503, "Слишком много сохранённых заданий фабрики.")
            operation = _operation(root, name)
            prior_device = "client-" + operation["id"] if operation else None
            same_name = []
            for path in jobs:
                previous_id = path.name.removesuffix(".operator.json")
                previous = _read_job(root, previous_id)
                if previous["name"].casefold() == name.casefold():
                    same_name.append((previous_id, previous, _result_peer(root, previous)))
            for previous_id, previous, peer in same_name:
                if _superseded_history(root, previous, prior_device):
                    continue
                # An earlier issuance of a PC is replaced by its later finished re-issue: only the latest record of
                # that PC is judged (Lab 11.11.2026: a re-issued package made the first record fail the archive check
                # and block the name for good).
                if peer and previous["status"] == "complete" and any(
                        other_peer == peer and other["status"] == "complete" and other["created"] > previous["created"]
                        for _, other, other_peer in same_name):
                    continue
                previous_status = package_status(previous_id)
                if previous_status.get("retired_complete") is True:
                    continue  # The latest generation is fully revoked: the state check below gives the precise answer.
                if previous_status["status"] in {"running", "unconfirmed"}:
                    raise support.Rejected(409, "Прежняя выдача этого ПК ещё выполняется или её исход неизвестен. Повтор не запущен.")
            if device and prior_device != device:
                binding = factory.inventory().get(device)
                if binding and binding.get("legacy") and operation is None:
                    raise support.Rejected(409, "Для прежней выдачи используйте начальный патч с сохранением доступа. Новый полный пакет можно выпустить после полного отзыва прежнего подключения.")
                raise support.Rejected(409, "Журнал фабрики не подтверждает выбранный ПК.")
            state = support.enrollment_state(prior_device) if prior_device else {}
            retired = state.get("state") == "revoked" and state.get("vpn_removal") == "confirmed"
            if new_generation:
                if not retired:
                    raise support.Rejected(409, "Новое поколение доступно после подтверждённого полного отзыва прежнего ПК.")
            elif retired:
                # The operator is told what to do instead of an unexplained factory failure (owner's decision 10.11.2026).
                raise support.Rejected(409, _RETIRED_NAME)
            elif device:
                factory._binding(device, client=True)
            launcher_stamp = _process_stamp(os.getpid())
            if not launcher_stamp:
                raise support.Rejected(503, "Не удалось закрепить личность исполнителя фабрики.")
            saved = {**intent, "created": time.time(), "status": "running", "before_operation_sha256": _operation_digest(root, name),
                     "launcher": {"pid": os.getpid(), "started_100ns": launcher_stamp}}
            body = {"name": name, "target_family": target_family, "new_generation": new_generation}
            if request.exists():
                if factory._json(root, request.relative_to(root).as_posix(), 4096) != body:
                    raise support.Rejected(409, "Сохранённый запрос выдачи имеет другие параметры.")
            else:
                _save(request, body, exclusive=True)
            _save(descriptor, saved, exclusive=True)
            worker = threading.Thread(target=_worker, args=(root, saved), daemon=True, name="helpnet-package-" + request_id[:8])
            _ACTIVE[request_id] = worker
        try:
            worker.start()
        except RuntimeError:
            _ACTIVE.pop(request_id, None)
            _save(descriptor, {**saved, "status": "failed", "finished": time.time(), "exit_code": None})
            raise support.Rejected(503, "Исполнитель фабрики не запустился. Можно повторить выдачу.") from None
    except FileExistsError as exc:
        raise support.Rejected(409, "Запрос уже существует. Прочитайте его состояние; повтор не запущен.") from exc
    except OSError as exc:
        raise support.Rejected(409, "Фабрика занята либо защищённое хранилище недоступно. Повтор не запущен.") from exc
    return package_status(request_id)


def _file_entry(device: str, kind: str, relative: str, path: Path) -> dict:
    info = path.stat()
    identifier = hashlib.sha256((device + "\0" + kind + "\0" + relative).encode("utf-8")).hexdigest()
    return {"id": identifier, "name": path.name, "size": info.st_size, "modified": info.st_mtime,
            "url": f"/api/helpnet/devices/{device}/files/{identifier}", "kind": kind, "_path": path}


def _linked(path: Path) -> bool:
    return path.is_symlink() or bool(getattr(path.lstat(), "st_file_attributes", 0) & 0x400)


def _workspace_files(device: str) -> tuple[Path | None, list[dict]]:
    base = data_subdir("helpnet_workspace")
    if _linked(base):
        raise support.Rejected(403, "Подмена папки контекста Helpnet отклонена.")
    root = base / device
    if not root.exists():
        return None, []
    if _linked(root) or not root.is_dir() or root.resolve().parent != base.resolve():
        raise support.Rejected(403, "Папка контекста не принадлежит этому ПК.")
    found = []
    pending = [(root, 0)]
    examined = 0
    while pending and len(found) < _MAX_FILES and examined < 2048:
        directory, depth = pending.pop()
        for path in sorted(islice(directory.iterdir(), 2049 - examined), key=lambda entry: entry.name.casefold()):
            examined += 1
            if examined > 2048:
                break
            if path.name.startswith(".") or path.name == "context-data" or _PRIVATE_NAMES.search(path.name) or _linked(path):
                continue
            if path.is_dir():
                if depth < 4:
                    pending.append((path, depth + 1))
            elif path.is_file() and path.suffix.lower() in _EXTENSIONS and 0 < path.stat().st_size <= _MAX_FILE:
                relative = path.relative_to(root).as_posix()
                safe = factory._plain(root, relative)
                found.append(_file_entry(device, "document", relative, safe))
                if len(found) >= _MAX_FILES:
                    break
    return root, found


def _entries(device: str) -> tuple[Path | None, list[dict]]:
    known = _known(device)
    workspace, entries = _workspace_files(device)
    try:
        root = factory._root()
        full = _full_package(root, known["label"], device, history=True)
        if full:
            state = support.enrollment_state(device)
            operation = _operation(root, known["label"])
            archived = state.get("state") == "revoked" or operation is None or "client-" + operation["id"] != device
            entries.append(_file_entry(device, "full-archived" if archived else "full", full.relative_to(root).as_posix(), full))
        factory._binding(device, client=True)
        catalog_path = factory._plain(root, "secrets/maintenance/catalog.json", exists=False)
        if catalog_path.exists():
            catalog = factory._json(root, catalog_path.relative_to(root).as_posix())
            packages = catalog.get("packages") if isinstance(catalog, dict) else None
            if not isinstance(packages, list) or len(packages) > 4000:
                raise support.Rejected(503, "Каталог патчей повреждён.")
            for entry in packages:
                if not isinstance(entry, dict) or entry.get("device") != device or entry.get("kind") not in {"initial_patch", "recovery"}:
                    continue
                try:
                    path = factory._validate_package(root, entry, device, entry["kind"], entry.get("operations"), entry.get("source_manifest_sha256"))
                    entries.append(_file_entry(device, "patch", path.relative_to(root).as_posix(), path))
                except support.Rejected:
                    continue
    except support.Rejected:
        pass  # A missing factory does not hide documents already created in this PC's chat.
    return workspace, sorted(entries, key=lambda entry: (entry["modified"], entry["name"]), reverse=True)[:_MAX_FILES]


def files(device: str) -> dict:
    try:
        workspace, entries = _entries(device)
        return {"workspace": str(workspace) if workspace else None,
                "files": [{key: value for key, value in entry.items() if key != "_path"} for entry in entries]}
    except OSError as exc:
        raise support.Rejected(503, "Файлы этого ПК временно недоступны.") from exc


def file_path(device: str, file_id: str) -> Path:
    if not factory._SHA.fullmatch(file_id):
        raise support.Rejected(404, "Файл не найден.")
    try:
        _, entries = _entries(device)
        match = next((entry for entry in entries if entry["id"] == file_id), None)
        if not match:
            raise support.Rejected(404, "Файл не найден в рабочем пространстве этого ПК.")
        return match["_path"]
    except OSError as exc:
        raise support.Rejected(503, "Файл этого ПК недоступен.") from exc
