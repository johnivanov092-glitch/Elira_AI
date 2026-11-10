"""Fixed installer protocol: operator plans on 8742, authenticated client pulls on private TLS 8743."""
from __future__ import annotations

import ipaddress
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator
from starlette.responses import FileResponse, JSONResponse

from app.api.routes.helpnet import DeviceId, checked
from app.application.it_ops import helpnet_maintenance as maintenance
from app.application.it_ops import helpnet_directory
from app.application.it_ops import helpnet_bootstrap
from app.infrastructure.it_ops.computer_inventory import ComputerInventory, POLL_MAX_BYTES
from app.infrastructure.it_ops.network_metric import NetworkMetricIntent, NetworkMetricInventory, NetworkMetricEvidence, intention
from app.infrastructure.it_ops.support import Rejected

Operation = Literal["registration.refresh", "ssh.repair", "vpn.repair", "rustdesk.repair", "endpoint.repair", "branding.repair", "module.update", "network.metric.set", "network.metric.restore"]
Component = Literal["registration", "ssh", "vpn", "rustdesk", "endpoint", "branding", "module", "network"]
Hash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$", strict=True)]
Secret = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{43}$", strict=True)]
Installation = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$", strict=True)]
RequestId = Annotated[str, Field(pattern=r"^(?:[a-f0-9]{32}|[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12})$", strict=True),
                      AfterValidator(lambda value: value.replace("-", ""))]
JobId = Annotated[str, Field(pattern=r"^maintenance-[a-f0-9]{32}$", strict=True)]
AccountSid = Annotated[str, Field(pattern=r"^S-1-5-21-[0-9]{1,10}-[0-9]{1,10}-[0-9]{1,10}-[0-9]{1,10}$", strict=True)]


class SanitizedRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def guarded(request):
            if request.url.path.startswith("/maintenance/"):
                client(request)  # Enforce the envelope before FastAPI reads/parses the body.
            else:
                operator(request)
            try:
                response = await handler(request)
            except RequestValidationError:
                # Validation errors must never echo a grant, credential, ticket or lease from a POST body.
                response = JSONResponse({"detail": "Некорректный запрос обслуживания Helpnet."}, status_code=422)
            if "bootstrap" in request.url.path:
                response.headers["Cache-Control"] = "no-store"
            return response
        return guarded


router = APIRouter(prefix="/api/helpnet", tags=["helpnet-maintenance"], route_class=SanitizedRoute)
private_router = APIRouter(prefix="/maintenance", route_class=SanitizedRoute)


class StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    def __repr_args__(self):
        sensitive = {"credential", "grant", "recovery_ticket", "claim", "lease", "code", "nonce"}
        return ((name, "[redacted]" if name in sensitive else value) for name, value in super().__repr_args__())


class BootstrapIssue(StrictBody):
    request_id: RequestId


class BootstrapProof(StrictBody):
    protocol: int = Field(ge=1, le=1, strict=True)
    device: DeviceId
    installation: Installation
    grant: Secret
    code: Annotated[str, Field(min_length=26, max_length=30, strict=True), AfterValidator(helpnet_bootstrap.normalize_code)]
    nonce: Secret


BootstrapId = Annotated[str, Field(pattern=r"^bootstrap-[a-f0-9]{32}$", strict=True)]


class Plan(StrictBody):
    request_id: RequestId
    operations: list[Operation] = Field(min_length=1, max_length=9)
    network_metric: NetworkMetricIntent | None = None

    @model_validator(mode="after")
    def fixed_metric_scope(self):
        try:
            intention(self.operations, self.network_metric.model_dump(exclude_none=True) if self.network_metric else None)
        except Rejected as exc:
            raise ValueError("Invalid fixed network metric scope") from exc
        return self


class Apply(StrictBody):
    request_id: RequestId
    plan_sha: Hash


class JobClose(StrictBody):
    job_id: JobId


class Download(StrictBody):
    request_id: RequestId
    kind: Literal["initial_patch", "recovery"]
    operations: list[Operation] | None = Field(default=None, min_length=1, max_length=9)


class ClientIdentity(StrictBody):
    protocol: int = Field(ge=1, le=1, strict=True)
    device: DeviceId
    installation: Installation
    credential: Secret


class Bootstrap(ClientIdentity):
    grant: Secret
    recovery_ticket: Secret | None = None
    request_id: RequestId | None = None


class InitialFailure(StrictBody):
    """A finished native attempt, never an authorization to install or resume."""
    protocol: int = Field(ge=1, le=1, strict=True)
    device: DeviceId
    installation: Installation
    grant: Secret
    request_id: RequestId
    manifest_sha256: Hash
    request_sha256: Hash
    journal_sha256: Hash
    phase: Literal["prepared"]
    code: Literal["precondition_changed", "package_invalid", "foreign_owner", "permission_denied", "recovery_required"]
    native_exit_code: int = Field(strict=True, ge=-2147483648, le=2147483647)
    native_started_at: int = Field(strict=True, ge=0)
    native_finished_at: int = Field(strict=True, ge=0)
    identity_preserved: bool = Field(strict=True)
    configuration_preserved: bool = Field(strict=True)
    module_absent: bool = Field(strict=True)
    no_active_child: bool = Field(strict=True)
    capture_complete: bool = Field(strict=True)

    @model_validator(mode="after")
    def definite_failure(self):
        if (self.native_exit_code == 0 or self.native_finished_at < self.native_started_at
                or self.native_finished_at - self.native_started_at > 660
                or not all((self.identity_preserved, self.configuration_preserved, self.module_absent,
                            self.no_active_child, self.capture_complete))):
            raise ValueError("Only a definite finished pre-bootstrap failure can be reported")
        return self


class InitialFailureReports(StrictBody):
    """Pins to the operator's retained, genuine owner reports, not client signatures."""
    native_and_absence_sha256: Hash
    preflight_sha256: Hash
    acl_repair_sha256: Hash


class InitialFailureObservations(StrictBody):
    identity_preserved: bool = Field(strict=True)
    configuration_bindings_preserved: bool = Field(strict=True)
    package_files_verified: bool = Field(strict=True)
    prepared_journal_absent: bool = Field(strict=True)
    local_journal_absent: bool = Field(strict=True)
    migration_journal_absent: bool = Field(strict=True)
    module_absent: bool = Field(strict=True)
    module_context_absent: bool = Field(strict=True)
    module_escrow_absent: bool = Field(strict=True)
    legacy_state_preserved: bool = Field(strict=True)
    maintenance_task: Literal["absent", "query_unavailable"]
    preflight_status: Literal["all_checked_prewrite_conditions_passed"]

    @model_validator(mode="after")
    def observed_bindings(self):
        # These are current package/identity/config bindings. They neither assert
        # no historical writes nor deny the explicitly reported Backup ACL repair.
        if any(value is not True for value in self.model_dump().values() if isinstance(value, bool)):
            raise ValueError("Required owner observations must be confirmed")
        return self


class InitialFailureResolution(StrictBody):
    """Explicit operator resolution of a finished failed attempt with absent journals.

    This is not a private client receipt, an installer phase claim, or authority
    to run/replay a package. Unknown task status remains unknown in the audit.
    """
    protocol: int = Field(ge=2, le=2, strict=True)
    origin: Literal["operator_attestation"]
    reason: Literal["native_failed_unknown"]
    phase: Literal["journal_absent"]
    installation: Installation
    hostname: str = Field(min_length=1, max_length=255, strict=True)
    job_id: JobId
    request_id: RequestId
    plan_sha: Hash
    package_sha256: Hash
    manifest_sha256: Hash
    request_sha256: Hash
    source_manifest_sha256: Hash
    native_exit_code: int = Field(strict=True, ge=-2147483648, le=2147483647)
    native_started_at: int = Field(strict=True, ge=0)
    native_process_started_at: int = Field(strict=True, ge=0)
    native_finished_at: int = Field(strict=True, ge=0)
    native_pid: int = Field(strict=True, ge=1, le=2147483647)
    capture_complete: bool = Field(strict=True)
    observed_at: int = Field(strict=True, ge=0)
    reports: InitialFailureReports
    observations: InitialFailureObservations

    @model_validator(mode="after")
    def finished_attempt(self):
        if (self.native_exit_code == 0 or not self.capture_complete
                or not self.native_started_at <= self.native_process_started_at <= self.native_finished_at <= self.observed_at
                or self.native_finished_at - self.native_started_at > 660
                or len(set(self.reports.model_dump().values())) != len(type(self.reports).model_fields)
                or any(ord(char) < 32 for char in self.hostname)):
            raise ValueError("Only bounded finished native failure and distinct owner reports are accepted")
        return self


class PartialInitialFailureReports(StrictBody):
    client_state_sha256: Hash
    native_attempt_sha256: Hash
    prepared_journal_sha256: Hash
    migration_journal_sha256: Hash
    metadata_receipt_sha256: Hash


class PartialInitialFailureObservations(StrictBody):
    identity_preserved: bool = Field(strict=True)
    configuration_bindings_preserved: bool = Field(strict=True)
    package_files_verified: bool = Field(strict=True)
    no_active_child: bool = Field(strict=True)
    module_absent: bool = Field(strict=True)
    worker_and_platform_match_package: bool = Field(strict=True)
    metadata_preserved_files_match: bool = Field(strict=True)
    maintenance_task: Literal["absent"]
    prepared_phase: Literal["prepared"]
    migration_phase: Literal["archived"]
    metadata_status: Literal["failed"]
    metadata_phase: Literal["worker_replaced"]
    registration_status: Literal["registered"]

    @model_validator(mode="after")
    def confirmed_partial_state(self):
        if any(value is not True for value in self.model_dump().values() if isinstance(value, bool)):
            raise ValueError("Partial recovery requires confirmed current ownership and quiescence")
        return self


class PartialInitialFailureResolution(InitialFailureResolution):
    """Retained real partial journals; neither absence nor successful completion."""
    protocol: int = Field(ge=3, le=3, strict=True)
    reason: Literal["metadata_update_failed"]
    phase: Literal["prepared"]
    # Older Setup journals did not retain this server field. All remaining
    # immutable pins are mandatory; the server supplies its own exact plan SHA.
    plan_sha: Hash | None = None
    reports: PartialInitialFailureReports
    observations: PartialInitialFailureObservations
    credential_sha256: Hash
    worker_sha256: Hash
    platform_sha256: Hash
    metadata_package_id: Hash


class PartialInitialPreflightFailureObservations(StrictBody):
    identity_preserved: bool = Field(strict=True)
    configuration_bindings_preserved: bool = Field(strict=True)
    package_files_verified: bool = Field(strict=True)
    no_active_child: bool = Field(strict=True)
    module_absent: bool = Field(strict=True)
    worker_and_platform_match_recovery: bool = Field(strict=True)
    metadata_preserved_files_match: bool = Field(strict=True)
    maintenance_task: Literal["absent"]
    prepared_phase: Literal["prepared"]
    migration_phase: Literal["archived"]
    metadata_status: Literal["failed"]
    metadata_phase: Literal["worker_replaced"]
    registration_status: Literal["registered"]

    @model_validator(mode="after")
    def confirmed_retained_state(self):
        if any(value is not True for value in self.model_dump().values() if isinstance(value, bool)):
            raise ValueError("Retry preflight recovery requires confirmed retained ownership and quiescence")
        return self


class PartialInitialPreflightFailureResolution(PartialInitialFailureResolution):
    """A fresh attempt failed while the previously attested metadata remained installed."""
    protocol: int = Field(ge=4, le=4, strict=True)
    reason: Literal["metadata_recovery_preflight_failed"]
    previous_initial_request_id: RequestId
    observations: PartialInitialPreflightFailureObservations

    @model_validator(mode="after")
    def distinct_original_request(self):
        if self.previous_initial_request_id == self.request_id:
            raise ValueError("The retained original attempt must differ from this retry")
        return self


class ComponentState(StrictBody):
    component: Component
    status: Literal["ok", "missing", "broken", "unknown"]
    ownership: Literal["owned", "absent", "foreign", "unknown"]
    version: str = Field(max_length=80, strict=True)
    fingerprint: Hash | None = None
    account_absent: bool | None = Field(default=None, strict=True)

    @model_validator(mode="after")
    def component_fields(self):
        if self.account_absent is not None and self.component != "ssh":
            raise ValueError("Account metadata is scoped to SSH")
        return self


class Inventory(StrictBody):
    version: int = Field(ge=1, le=1, strict=True)
    capabilities: list[Operation] = Field(max_length=9)
    components: list[ComponentState] = Field(max_length=8)
    module_source_sha256: Hash | None = None
    computer: ComputerInventory | None = None
    network_metric: NetworkMetricInventory | None = None

    @model_validator(mode="after")
    def unique_fields(self):
        if len(set(self.capabilities)) != len(self.capabilities) or len({item.component for item in self.components}) != len(self.components):
            raise ValueError("Duplicate inventory field")
        if self.module_source_sha256 is not None and not any(
            item.component == "module" and item.status == "ok" and item.ownership == "owned" for item in self.components
        ):
            raise ValueError("Module source proof requires a healthy owned module")
        return self


class Poll(ClientIdentity):
    claim: Secret
    inventory: Inventory | None = None
    progress: Progress | None = None
    reconcile_request_id: RequestId | None = None
    reconcile_manifest_sha256: Hash | None = None
    reconcile_request_sha256: Hash | None = None

    @model_validator(mode="after")
    def reconcile_fields(self):
        fields = (self.reconcile_request_id, self.reconcile_manifest_sha256, self.reconcile_request_sha256)
        if any(value is not None for value in fields) and not all(value is not None for value in fields):
            raise ValueError("Incomplete reconciliation proof")
        if fields[0] is not None and (self.inventory is not None or self.progress is not None):
            raise ValueError("Receipt reconciliation cannot ingest inventory")
        return self


class Lease(ClientIdentity):
    job_id: JobId
    lease: Secret


class Evidence(StrictBody):
    network_metric: NetworkMetricEvidence | None = None
    version: str | None = Field(default=None, max_length=80, strict=True)
    fingerprint: Hash | None = None
    identity_preserved: bool | None = Field(default=None, strict=True)
    configuration_preserved: bool | None = Field(default=None, strict=True)
    service_running: bool | None = Field(default=None, strict=True)
    task_ready: bool | None = Field(default=None, strict=True)
    original_installer_sid_preserved: bool | None = Field(default=None, strict=True)
    account_recreated: bool | None = Field(default=None, strict=True)
    old_account_sid: AccountSid | None = None
    new_account_sid: AccountSid | None = None
    native_exit_code: int | None = Field(default=None, strict=True, ge=-2147483648, le=2147483647)


class Receipt(StrictBody):
    operation: Operation
    status: Literal["verified", "failed", "skipped"]
    code: Literal["verified", "already_current", "component_missing", "foreign_owner", "precondition_changed", "package_invalid",
                  "permission_denied", "native_failed", "postcondition_failed", "reboot_required", "cancelled", "interrupted", "recovery_required"]
    evidence: Evidence


class Progress(StrictBody):
    version: int = Field(ge=1, le=1, strict=True)
    job_id: JobId
    plan_sha: Hash
    phase: Literal["package", "operation"]
    ordinal: int = Field(ge=0, le=9, strict=True)
    operation: Operation | None
    receipts: list[Receipt] = Field(max_length=9)


Poll.model_rebuild()


class Completion(Lease):
    receipts: list[Receipt] = Field(min_length=1, max_length=9)


def operator(request):
    server = request.scope.get("server")
    if (not server or server[1] != 8742 or not request.client or request.client.host != "127.0.0.1"
            or request.headers.get("host", "").lower() not in {"127.0.0.1:8742", "localhost:8742"}
            or any(name in request.headers for name in ("forwarded", "x-forwarded-for", "x-forwarded-proto"))):
        raise HTTPException(403, "Управление обслуживанием доступно только оператору Helpnet.")


def client(request):
    server = request.scope.get("server")
    try:
        address = ipaddress.IPv4Address(request.client.host) if request.client else None
    except ipaddress.AddressValueError:
        address = None
    size = request.headers.get("content-length", "")
    if (request.url.scheme != "https" or not server or server[1] != 8743 or address is None
            or not ipaddress.IPv4Address("10.203.77.130") <= address <= ipaddress.IPv4Address("10.203.77.223")
            or request.url.query or any(name in request.headers for name in ("forwarded", "x-forwarded-for", "x-forwarded-proto", "transfer-encoding"))):
        raise HTTPException(403, "Требуется прямое TLS-соединение модуля через VPN Helpnet.")
    maximum = POLL_MAX_BYTES if request.url.path == "/maintenance/poll" else 32768
    if not size.isascii() or not size.isdecimal() or len(size) > len(str(maximum)) or not 1 <= int(size) <= maximum:
        raise HTTPException(413, "Превышен размер запроса обслуживания.")
    return str(address)


@router.get("/maintenance/devices")
def devices(request: Request):
    operator(request)
    return checked(maintenance.devices)


@router.get("/directory/sync")
def directory_status(request: Request):
    operator(request)
    return helpnet_directory.status()


@router.post("/directory/sync")
def directory_retry(request: Request):
    operator(request)
    return checked(helpnet_directory.retry)


@router.get("/devices/{device}/maintenance")
def status(device: DeviceId, request: Request):
    operator(request)
    return checked(maintenance.status, device)


@router.post("/devices/{device}/maintenance/plan")
def plan(device: DeviceId, body: Plan, request: Request):
    operator(request)
    return checked(maintenance.plan, device, body.request_id, body.operations,
                   body.network_metric.model_dump(exclude_none=True) if body.network_metric else None)


@router.post("/devices/{device}/maintenance/apply")
def apply(device: DeviceId, body: Apply, request: Request):
    operator(request)
    return checked(maintenance.apply, device, body.request_id, body.plan_sha)


@router.delete("/devices/{device}/maintenance/job")
def cancel(device: DeviceId, request: Request):
    operator(request)
    return checked(maintenance.cancel, device)


@router.post("/devices/{device}/maintenance/job/close")
def close(device: DeviceId, body: JobClose, request: Request):
    operator(request)
    return checked(maintenance.close, device, body.job_id)


@router.post("/devices/{device}/maintenance/finalize")
def finalize(device: DeviceId, body: Apply, request: Request):
    operator(request)
    return checked(maintenance.finalize, device, body.request_id, body.plan_sha)


@router.post("/devices/{device}/maintenance/initial-failure-resolution")
def resolve_initial_failure(device: DeviceId, body: InitialFailureResolution, request: Request):
    operator(request)
    job = checked(maintenance.resolve_initial_failure, device, body.model_dump())
    return {"protocol": 2, "device": job["device"], "job_id": job["id"], "state": job["state"],
            "error": job["error"], "origin": "operator_attestation"}


@router.post("/devices/{device}/maintenance/partial-initial-failure-resolution")
def partial_initial_failure_resolution(device: DeviceId, body: PartialInitialFailureResolution, request: Request):
    operator(request)
    job = checked(maintenance.resolve_partial_initial_failure, device, body.model_dump())
    return {"protocol": 3, "device": device, "job_id": job["id"], "state": job["state"],
            "error": job["error"], "origin": "operator_attestation"}


@router.post("/devices/{device}/maintenance/partial-initial-preflight-failure-resolution")
def partial_initial_preflight_failure_resolution(device: DeviceId, body: PartialInitialPreflightFailureResolution, request: Request):
    operator(request)
    job = checked(maintenance.resolve_partial_initial_preflight_failure, device, body.model_dump())
    return {"protocol": 4, "device": device, "job_id": job["id"], "state": job["state"],
            "error": job["error"], "origin": "operator_attestation"}


@router.post("/devices/{device}/maintenance/package-download")
def download(device: DeviceId, body: Download, request: Request):
    operator(request)
    path = checked(maintenance.download, device, body.request_id, body.kind, body.operations)
    return FileResponse(path, media_type="application/zip", filename=path.name, headers={"Cache-Control": "no-store"})


@private_router.post("/bootstrap")
def bootstrap(body: Bootstrap, request: Request):
    return checked(maintenance.bootstrap, body.model_dump(), client(request))


@private_router.post("/initial-failure")
def initial_failure(body: InitialFailure, request: Request):
    job = checked(maintenance.initial_failure, body.model_dump(), client(request))
    return {"protocol": 1, "device": job["device"], "job_id": job["id"], "state": job["state"], "error": job["error"]}


@private_router.post("/poll")
def poll(body: Poll, request: Request):
    return checked(maintenance.poll, body.model_dump(exclude_none=True), client(request))


@private_router.post("/package")
def package(body: Lease, request: Request):
    path = checked(maintenance.package, body.model_dump(), client(request))
    return FileResponse(path, media_type="application/zip", filename=path.name, headers={"Cache-Control": "no-store"})


@private_router.post("/complete")
def complete(body: Completion, request: Request):
    job = checked(maintenance.complete, body.model_dump(exclude_none=True), client(request))
    return {"protocol": 1, "device": job["device"], "job_id": job["id"], "state": job["state"], "error": job["error"]}


@router.get("/maintenance/bootstrap-installer")
def bootstrap_installer(request: Request):
    operator(request)
    path = checked(helpnet_bootstrap.installer)
    return FileResponse(path, media_type="application/vnd.microsoft.portable-executable", filename="Helpnet-Setup.exe",
                        headers={"Cache-Control": "no-store"})


@router.get("/devices/{device}/maintenance/bootstrap-code")
def bootstrap_code_status(device: DeviceId, request: Request):
    operator(request)
    return checked(helpnet_bootstrap.status, device)


@router.post("/devices/{device}/maintenance/bootstrap-code")
def bootstrap_code_issue(device: DeviceId, body: BootstrapIssue, request: Request):
    operator(request)
    return checked(helpnet_bootstrap.issue, device, body.request_id)


@router.post("/devices/{device}/maintenance/bootstrap-code/{issue_id}/replace")
def bootstrap_code_replace(device: DeviceId, issue_id: BootstrapId, body: BootstrapIssue, request: Request):
    operator(request)
    return checked(helpnet_bootstrap.replace, device, issue_id, body.request_id)


@router.delete("/devices/{device}/maintenance/bootstrap-code/{issue_id}")
def bootstrap_code_revoke(device: DeviceId, issue_id: BootstrapId, request: Request):
    operator(request)
    return checked(helpnet_bootstrap.revoke, device, issue_id)


@private_router.post("/bootstrap-redeem")
def bootstrap_code_redeem(body: BootstrapProof, request: Request):
    return checked(helpnet_bootstrap.redeem, body.model_dump(), client(request))


@private_router.post("/bootstrap-package")
def bootstrap_code_package(body: BootstrapProof, request: Request):
    path = checked(helpnet_bootstrap.package, body.model_dump(), client(request))
    return FileResponse(path, media_type="application/zip", filename="Helpnet-Maintenance.zip", headers={"Cache-Control": "no-store"})


@private_router.post("/bootstrap-status")
def bootstrap_code_client_status(body: BootstrapProof, request: Request):
    return checked(helpnet_bootstrap.client_status, body.model_dump(), client(request))
