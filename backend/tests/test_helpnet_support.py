"""The operator and device interfaces must stay isolated across retries and revocation."""
import asyncio
import hashlib
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi import FastAPI

from app.api import helpnet_registration
from app.api.routes import helpnet
from app.application.it_ops import support_chat
from app.infrastructure.it_ops import support

DEVICE = "client-" + "a" * 24
TOKEN = "x" * 43
ADDRESS = "10.203.77.131"
HANDLE = "1" * 32


@pytest.fixture(autouse=True)
def isolate_support(tmp_path, monkeypatch):
    monkeypatch.setattr(support, "data_file", lambda name: tmp_path / name)
    monkeypatch.setenv("ELIRA_DATA_DIR", str(tmp_path))


def call(app, method, path, *, address=ADDRESS, tls=True, **kwargs):
    async def send():
        transport = httpx.ASGITransport(app=app, client=(address, 1234))
        async with httpx.AsyncClient(transport=transport, base_url=("https" if tls else "http") + "://test") as client:
            return await client.request(method, path, **kwargs)
    return asyncio.run(send())


def issue(device=DEVICE, address=ADDRESS):
    operator = FastAPI()
    operator.include_router(helpnet.router)
    response = call(operator, "POST", "/api/helpnet/grants", json={
        "device": device, "label": "Marina", "address": address,
        "grant_hash": hashlib.sha256(TOKEN.encode()).hexdigest()})
    assert response.status_code == 200
    return operator


def receive(path="/register", device=DEVICE, install=HANDLE, token=TOKEN, **options):
    return call(helpnet_registration.app, "POST", path, headers={"Authorization": "Bearer " + token},
                json={"device": device, "hostname": "DESKTOP-MARINA", "installation": install}, **options)


def test_registration_retry_folder_and_revocation():
    op = issue()
    root = "/api/helpnet/devices"
    assert call(op, "GET", root).json() == []
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert [r.status_code for r in pool.map(lambda _: receive(), range(6))] == [200] * 6
    assert len(call(op, "GET", root).json()) == 1
    assert len(call(op, "GET", f"{root}/{DEVICE}/events").json()) == 1
    assert receive(install="2" * 32).status_code == 409
    assert call(op, "PUT", f"{root}/{DEVICE}/company", json={"company": "Репроцентр"}).is_success
    assert call(op, "GET", root).json()[0]["company"] == "Репроцентр"
    assert call(op, "DELETE", f"{root}/{DEVICE}").is_success
    assert receive().status_code == 410
    assert call(op, "DELETE", f"{root}/{DEVICE}").is_success
    assert len(call(op, "GET", f"{root}/{DEVICE}/events").json()) == 2


def test_callback_has_no_management_routes_and_checks_origin():
    issue()
    assert call(helpnet_registration.app, "GET", "/api/helpnet/devices").status_code == 404
    assert receive(tls=False).status_code == 403
    assert receive(address="10.203.77.132").status_code == 403
    assert receive(token="y" * 43).status_code == 403
    assert support.devices() == []
    assert receive().is_success
    assert receive("/retire", install="2"*32).status_code == 409
    assert receive("/retire").is_success
    assert receive("/retire").is_success
    assert receive().status_code == 410


def test_operator_can_reenroll_only_after_a_fresh_pinned_receipt():
    issue()
    assert receive().is_success
    assert receive("/retire").is_success
    revoked_at = support.devices()[0]["revoked"]
    token = "n" * 43
    digest = hashlib.sha256(token.encode()).hexdigest()
    support.reserve_reenrollment(DEVICE, "Marina", ADDRESS, revoked_at, digest)
    support.reserve_reenrollment(DEVICE, "Marina", ADDRESS, revoked_at, digest)
    assert receive().status_code == 410
    assert receive(token=token).status_code == 409
    assert support.devices()[0]["revoked"] == revoked_at
    with pytest.raises(support.Rejected):
        support.issue("client-"+"b"*24, "other", ADDRESS, digest)
    with pytest.raises(support.Rejected):
        support.register(DEVICE, token, ADDRESS, HANDLE, "OTHER", "host-key")
    with pytest.raises(support.Rejected):
        support.register(DEVICE, token, "10.203.77.150", HANDLE, "DESKTOP-MARINA", "host-key")
    for _ in range(2):
        support.register(DEVICE, token, ADDRESS, HANDLE, "DESKTOP-MARINA", "host-key")
    assert [e["kind"] for e in support.history(DEVICE)] == ["registered","revoked","reregistered"]
    assert support.target(DEVICE)["host_key"] == "host-key"
    assert receive(token=TOKEN).status_code == 403
    assert receive("/retire", token=TOKEN).status_code == 403
    assert len(support.devices()) == 1


def test_operator_revocation_cancels_a_pending_reenrollment():
    issue()
    assert receive().is_success
    assert receive("/retire").is_success
    new_token = "y" * 43
    support.reserve_reenrollment(DEVICE, "Marina", ADDRESS, support.devices()[0]["revoked"],
                                 hashlib.sha256(new_token.encode()).hexdigest())
    support.revoke(DEVICE)
    assert receive(token=new_token).status_code == 403


def test_chat_is_scoped_idempotent_and_rechecks_revocation(monkeypatch):
    from app.api.routes import code_agent_routes
    op = issue()
    other = "client-" + "b" * 24
    issue(other, "10.203.77.132")
    assert receive().is_success
    assert receive(device=other, address="10.203.77.132").is_success
    calls = []
    def mock_model(**kwargs):
        calls.append(kwargs)
        yield {"type": "run_started", "run_id": kwargs["run_id"]}
        yield {"type": "final_response", "text": "Локальный ответ."}
        yield {"type": "done", "ok": True, "steps": 1, "stop_reason": "answer"}
    monkeypatch.setattr(code_agent_routes, "stream_delivery_session", mock_model)
    url = f"/api/helpnet/devices/{DEVICE}/messages"
    q = {"text": "Закрытый текст Марины", "request_id": "c" * 32}
    assert call(op, "POST", url, json=q).is_success
    assert call(op, "POST", url, json=q).is_success
    assert len(calls) == 1
    assert call(op, "POST", f"/api/helpnet/devices/{other}/messages", json={**q,"text":"Другой ПК"}).is_success
    assert "Закрытый текст Марины" not in str(calls[1])
    def revoke_during_reply(**kwargs):
        support.revoke(DEVICE)
        yield {"type": "final_response", "text": "Устаревший ответ"}
    monkeypatch.setattr(code_agent_routes, "stream_delivery_session", revoke_during_reply)
    assert call(op, "POST", url, json={**q,"request_id":"d"*32}).status_code == 410
    assert all(e["body"] != "Устаревший ответ" for e in support.history(DEVICE))


def test_watch_recovery_deduplication_and_revoked_inflight_result(monkeypatch):
    clock = [1700000000.]
    monkeypatch.setattr(support.time, "time", lambda: clock[0])
    issue()
    assert receive().is_success
    assert support.claim_watch() is None
    support.start_watch(DEVICE, 5)
    job = support.claim_watch()
    assert support.claim_watch() is None
    clock[0] += 61
    recovered = support.claim_watch()
    support.finish_watch(job, [("old", "stale")])
    support.finish_watch(recovered, [("item1", "event")])
    clock[0] += 31
    support.finish_watch(support.claim_watch(), [("item1","event")])
    clock[0] += 31
    late = support.claim_watch()
    support.revoke(DEVICE)
    support.finish_watch(late, [("item2", "late")])
    history = [e["body"] for e in support.history(DEVICE)]
    assert history.count("event") == 1 and "stale" not in history and "late" not in history
    assert support.watch_state(DEVICE)["state"] == "stopped"


def test_pin_and_operator_full_withdrawal(monkeypatch):
    import base64
    from app.application.it_ops import helpnet_disconnect
    key = "ssh-ed25519 " + base64.b64encode(b"\0\0\0\vssh-ed25519\0\0\0 " + b"k"*32).decode()
    op = issue()
    assert receive().is_success
    support.register(DEVICE,TOKEN,ADDRESS,HANDLE,"DESKTOP-MARINA",key)
    with pytest.raises(support.Rejected):
        support.register(DEVICE,TOKEN,ADDRESS,HANDLE,"DESKTOP-MARINA",key[:-1]+"B")
    assert support.target(DEVICE)["host_key"] == key
    monkeypatch.delenv("ELIRA_HELPNET_OPERATOR_ROOT", raising=False)
    root = f"/api/helpnet/devices/{DEVICE}/helpnet"
    assert call(op,"DELETE",root).status_code == 503
    assert receive().status_code == 410
    lease,_ = support.claim_disconnection(DEVICE)
    support.finish_disconnection(DEVICE,lease,True)
    assert call(op,"DELETE",root).json()["vpn_revoked"]
    assert [r["kind"] for r in support.history(DEVICE)].count("disconnected") == 1


def test_mcp_worker_cannot_probe_without_device_key(tmp_path, monkeypatch):
    from app.application.it_ops import helpnet_diagnostics
    monkeypatch.setenv("ELIRA_HELPNET_SSH_ROOT", str(tmp_path/"absent-profiles"))
    issue()
    assert receive().is_success
    with pytest.raises(support.Rejected, match="ключ"):
        helpnet_diagnostics.collect(DEVICE, "snapshot", {})


def test_service_repair_permit_is_scoped_and_consumed_once():
    issue()
    assert receive().is_success
    support.start_watch(DEVICE,5,"Spooler",False)
    read_only = support.claim_watch()
    assert support.observe_service(read_only,"Stopped") is None
    support.stop_watch(DEVICE)
    support.start_watch(DEVICE,5,"Spooler",True)
    watch = support.claim_watch()
    token = support.observe_service(watch,"Stopped")
    assert token and support.observe_service(watch,"Stopped") is None
    with pytest.raises(support.Rejected):
        support.consume_service_permit(DEVICE,"OtherService",token)
    support.consume_service_permit(DEVICE,"Spooler",token)
    with pytest.raises(support.Rejected):
        support.consume_service_permit(DEVICE,"Spooler",token)
    assert support.unread_alerts() == 2
    support.mark_read(DEVICE,support.history(DEVICE)[-1]["id"])
    assert support.unread_alerts() == 0
    support.stop_watch(DEVICE)
    support.start_watch(DEVICE,5,"Spooler",True)
    cancelled = support.observe_service(support.claim_watch(),"Stopped")
    support.stop_watch(DEVICE)
    with pytest.raises(support.Rejected):
        support.consume_service_permit(DEVICE,"Spooler",cancelled)


def test_chat_watch_command_retry_does_not_restart_or_call_model(monkeypatch):
    from app.api.routes import code_agent_routes
    from app.application.it_ops import helpnet_watch
    monkeypatch.setattr(helpnet_watch, "start_worker", lambda: None)
    monkeypatch.setattr(code_agent_routes, "stream", lambda **k: pytest.fail("No agent expected"))
    issue()
    assert receive().is_success
    answer=support_chat.reply(DEVICE,"Следи за Проводником 30 минут","c"*32)
    assert answer == support_chat.reply(DEVICE,"Следи за Проводником 30 минут","c"*32)
    assert len([e for e in support.history(DEVICE) if e["kind"]=="watch"]) == 1
    support_chat.reply(DEVICE,"Останови наблюдение","d"*32)
    assert support.watch_state(DEVICE)["state"]=="stopped"


def test_lost_service_start_ack_is_not_replayed(monkeypatch):
    from app.application.it_ops import helpnet_watch
    issue()
    assert receive().is_success
    clock = [1700000000.]
    monkeypatch.setattr(support.time, "time", lambda: clock[0])
    support.start_watch(DEVICE,5,"Spooler",True)
    starts = []
    def transport(device, method, args):
        if method == "service_status":
            return {"service":"Spooler","state":"Stopped"}
        assert method == "service_start" and device == DEVICE
        support.consume_service_permit(device,args["service"],args["permit"])
        starts.append(device)
        raise support.Rejected(502,"Соединение потеряно после команды")
    monkeypatch.setattr(helpnet_watch.helpnet_diagnostics,"collect",transport)
    assert helpnet_watch.tick()
    clock[0] += 31
    assert helpnet_watch.tick()
    assert starts == [DEVICE]
    assert any("не подтверждён" in e["body"] for e in support.history(DEVICE))
