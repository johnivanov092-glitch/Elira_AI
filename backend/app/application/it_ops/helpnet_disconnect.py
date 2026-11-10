"""Invoke the operator's existing enrollment coordinator; clients cannot select this command."""
import os
import logging
import subprocess
import sys
import threading
from pathlib import Path

from app.infrastructure.it_ops import support

logger = logging.getLogger(__name__)
_lock = threading.Lock()
_stop = threading.Event()
_thread: threading.Thread | None = None
_directory_sync = False


def _call_coordinator(device: str, label: str) -> bool:
    root = os.getenv("ELIRA_HELPNET_OPERATOR_ROOT")
    if not root or os.name != "nt" or os.getenv("COMPUTERNAME", "").upper() != "HOME-PC01":
        raise support.Rejected(503, "Регистрация отозвана. Для отзыва VPN требуется рабочее место оператора Helpnet.")
    helper = Path(root) / "scripts" / "revoke-elira-peer.py"
    if not helper.is_file():
        raise support.Rejected(503, "Не найден модуль отзыва VPN Helpnet.")
    result = subprocess.run([sys.executable, "-X", "utf8", str(helper), "--device", device, "--label", label],
                            capture_output=True, timeout=180, creationflags=subprocess.CREATE_NO_WINDOW)
    return result.returncode == 0 and result.stdout.strip() == ("HELPNET_VPN_REVOKED " + device).encode()

def disconnect(device: str):
    lease, label = support.claim_disconnection(device)
    if lease is None:
        return
    confirmed = False
    try:
        confirmed = _call_coordinator(device, label)
        if not confirmed:
            raise support.Rejected(503, "Отзыв VPN не подтверждён. Проверьте доступ к серверному реестру и повторите.")
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise support.Rejected(503, "Не удалось подтвердить отзыв VPN. Доступ из Элиры закрыт.") from exc
    finally:
        support.finish_disconnection(device, lease, confirmed)


def process_pending() -> None:
    from app.application.it_ops.helpnet_agent import cancel_device
    from app.application.it_ops.helpnet_diagnostics import cancel

    for device in support.pending_disconnections():
        if _stop.is_set():
            break
        try:
            cancel_device(device)
            cancel(device)
            disconnect(device)
        except support.Rejected as exc:
            logger.warning("Helpnet disconnect remains unconfirmed for %s (HTTP %s)", device, exc.status)
        except Exception:
            logger.exception("Helpnet disconnect worker failed for %s", device)


def _worker() -> None:
    while not _stop.is_set():
        try:
            process_pending()
        except Exception:
            logger.exception("Helpnet disconnect queue unavailable")
        if _directory_sync and not _stop.is_set():
            from app.application.it_ops import helpnet_directory
            helpnet_directory.process_pending(operator_role=True)
        _stop.wait(10)


def start_worker(*, directory_sync=False) -> None:
    global _thread, _directory_sync
    if not os.getenv("ELIRA_HELPNET_OPERATOR_ROOT"):
        return
    with _lock:
        _directory_sync = _directory_sync or directory_sync
        if _thread is not None and _thread.is_alive():
            return
        _stop.clear()
        _thread = threading.Thread(target=_worker, name="helpnet-disconnect", daemon=True)
        _thread.start()


def stop_worker() -> None:
    global _directory_sync
    with _lock:
        _stop.set()
        _directory_sync = False
        thread = _thread
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout=5)
