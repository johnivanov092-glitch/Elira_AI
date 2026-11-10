"""Additive tables for the fixed Helpnet installer protocol, in the existing support DB."""

LEGACY_OPERATIONS = (
    "registration.refresh", "ssh.repair", "vpn.repair", "rustdesk.repair",
    "endpoint.repair", "branding.repair", "module.update",
)
OPERATIONS = (*LEGACY_OPERATIONS, "network.metric.set", "network.metric.restore")
COMPONENTS = ("registration", "ssh", "vpn", "rustdesk", "endpoint", "branding", "module", "network")
RECEIPT_CODES = (
    "verified", "already_current", "component_missing", "foreign_owner", "precondition_changed",
    "package_invalid", "permission_denied", "native_failed", "postcondition_failed", "reboot_required",
    "cancelled", "interrupted", "recovery_required",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS maintenance_credentials (
    device TEXT PRIMARY KEY REFERENCES devices(id), installation TEXT NOT NULL,
    token_hash TEXT NOT NULL, created REAL NOT NULL, disabled INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS maintenance_inventory (
    device TEXT PRIMARY KEY REFERENCES devices(id), revision INTEGER NOT NULL,
    payload TEXT NOT NULL, last_seen REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS maintenance_jobs (
    id TEXT PRIMARY KEY, device TEXT NOT NULL REFERENCES devices(id), request_id TEXT NOT NULL,
    plan_json TEXT NOT NULL, plan_sha TEXT NOT NULL, state TEXT NOT NULL,
    created REAL NOT NULL, expires REAL NOT NULL, lease_hash TEXT, lease_until REAL,
    attempt INTEGER NOT NULL DEFAULT 0, receipts_json TEXT NOT NULL DEFAULT '[]', error TEXT,
    finalization_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE(device,request_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS maintenance_one_job ON maintenance_jobs(device)
    WHERE state IN ('planned','queued','running','cancel_requested','unconfirmed','awaiting_receipt','finalizing');
CREATE TABLE IF NOT EXISTS maintenance_recovery_tickets (
    id TEXT PRIMARY KEY, device TEXT NOT NULL REFERENCES devices(id), installation TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE, created REAL NOT NULL, expires REAL NOT NULL, used REAL
);
CREATE TABLE IF NOT EXISTS maintenance_downloads (
    device TEXT NOT NULL REFERENCES devices(id), request_id TEXT NOT NULL, kind TEXT NOT NULL,
    operations_json TEXT NOT NULL, descriptor_json TEXT NOT NULL, created REAL NOT NULL,
    job_id TEXT REFERENCES maintenance_jobs(id), PRIMARY KEY(device,request_id)
);
"""

# Created only by an authenticated progress mutation. Keep the support schema at
# version 4 so the previous application can ignore this additive telemetry.
PROGRESS_SCHEMA = """CREATE TABLE IF NOT EXISTS maintenance_job_progress (
    job_id TEXT PRIMARY KEY REFERENCES maintenance_jobs(id), payload_json TEXT NOT NULL,
    first_received_at REAL NOT NULL, phase_received_at REAL NOT NULL, last_received_at REAL NOT NULL
)"""


# Lazily created by authenticated bootstrap mutations. Old schema-4 readers ignore these tables.
BOOTSTRAP_SCHEMA = """
CREATE TABLE IF NOT EXISTS maintenance_bootstrap_codes (
    id TEXT PRIMARY KEY, device TEXT NOT NULL REFERENCES devices(id), request_id TEXT NOT NULL,
    package_request_id TEXT NOT NULL, job_id TEXT NOT NULL REFERENCES maintenance_jobs(id), plan_sha TEXT NOT NULL,
    code_hash TEXT NOT NULL UNIQUE, identity TEXT NOT NULL, binding TEXT NOT NULL,
    created REAL NOT NULL, expires REAL NOT NULL, package_expires REAL NOT NULL,
    claimed REAL, nonce_hash TEXT, revoked REAL, replaced_by TEXT,
    UNIQUE(device,request_id)
);
CREATE INDEX IF NOT EXISTS maintenance_bootstrap_device ON maintenance_bootstrap_codes(device,created);
CREATE TABLE IF NOT EXISTS maintenance_bootstrap_limits (
    scope TEXT NOT NULL, key TEXT NOT NULL, started REAL NOT NULL, attempts INTEGER NOT NULL,
    updated REAL NOT NULL, PRIMARY KEY(scope,key)
);
"""
