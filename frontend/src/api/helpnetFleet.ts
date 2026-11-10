import { helpnetRequest } from "./helpnet";
import type { ApiRequestOptions } from "./client";
import type { MaintenanceJob, MaintenanceState } from "../workspace/HelpnetMaintenance";

export type FleetIssue = { code: string; severity: "warning" | "error"; message: string };
export type FleetWindow = { until: number; reason: string; scope: "device" | "company"; id: string | null };
export type FleetDevice = {
  id: string; hostname: string | null; description: string; folder_id: string | null;
  company_id: string | null; company_name: string; company_path: string;
  last_contact: { at: number; source: "registration" | "maintenance" | "watch" } | null;
  disk: { free_bytes: number; observed_at: number } | null;
  unread: number; notify_unread: number;
  watch: { state: string; error: string | null; last_ok: number | null; until: number | null } | null;
  maintenance: Pick<MaintenanceState, "state" | "credential_ready" | "last_seen" | "inventory_revision" | "components" | "job" | "module_source_sha256">;
  issues: FleetIssue[]; maintenance_window: FleetWindow | null; device_window: FleetWindow | null;
  component_deliveries: Record<string, { source_sha256: string; created_at: number; job_id: string }>;
};
export type FleetCompany = {
  id: string | null; name: string; device_count: number; attention_count: number;
  stale_count: number; notify_unread: number; window_until: number | null;
};
export type FleetSnapshot = {
  as_of: number; folders: { id: string; name: string; parent_id: string | null }[];
  devices: FleetDevice[]; companies: FleetCompany[];
};
export type UpdateOperation = "module.update" | "branding.repair";
export type UpdatePlan = {
  id: string; device: string; request_id: string; state: string; plan_sha: string;
  operations: UpdateOperation[]; expires: number; inventory_revision: number; package_sha256: string;
  actions: { operation: UpdateOperation; action: string }[];
};
export type UpdateTarget = { device: string; stage: "lab" | "pilot" | "company"; operations: UpdateOperation[] };
export type UpdateRollout = {
  id: string; request_id: string; created: number; source_sha256: string; operations: UpdateOperation[];
  state: "ready" | "planned" | "running" | "blocked" | "stopped" | "completed" | "preparing" | "applying";
  index: number; total: number; targets: UpdateTarget[]; current: UpdateTarget | null;
  plan: UpdatePlan | null; job: MaintenanceJob | null; can_advance: boolean; receipt_observed_at: number | null; error: string | null;
  last_completed_target?: UpdateTarget | null; last_completed_job?: MaintenanceJob | null;
};
export type UpdateCatalog = {
  as_of: number; source_ready: boolean; source_sha256: string | null; release_notes: string[];
  components: { component: string; title: string; operation: UpdateOperation | null;
    available_version: string | null; description: string; comparison: "source" | "version" | "unavailable" }[];
  devices: { device: string; components: { component: string; installed_version: string | null;
    available_version: string | null; state: "current" | "update_available" | "unknown" | "repair_needed"; reason: string;
    comparison?: "source" | "version" | "unavailable" }[] }[];
  rollouts: UpdateRollout[];
};
export type CreateRollout = {
  request_id: string; source_sha256: string; lab_device: string; pilot_device: string | null;
  company_id: string | null; group_devices: string[]; operations: UpdateOperation[];
};

export const fetchFleet = (options?: ApiRequestOptions) => helpnetRequest<FleetSnapshot>("/api/helpnet/fleet", options);
export const fetchUpdateCatalog = (options?: ApiRequestOptions) => helpnetRequest<UpdateCatalog>("/api/helpnet/updates", options);
export const createRollout = (body: CreateRollout) => helpnetRequest<UpdateRollout>("/api/helpnet/updates/rollouts", { method: "POST", body, timeoutMs: 240_000 });
export const rolloutAction = (id: string, action: "prepare" | "apply" | "advance" | "stop", body: object) =>
  helpnetRequest<UpdateRollout>(`/api/helpnet/updates/rollouts/${encodeURIComponent(id)}/${action}`, { method: "POST", body, timeoutMs: 240_000 });
export const setFleetWindow = (scope: "device" | "company", id: string | null, minutes: number, reason: string) =>
  helpnetRequest("/api/helpnet/fleet/windows", { method: "PUT", body: { scope, id, minutes, reason } });
export const clearFleetWindow = (scope: "device" | "company", id: string | null) =>
  helpnetRequest(`/api/helpnet/fleet/windows?scope=${scope}${id === null ? "" : `&id=${encodeURIComponent(id)}`}`, { method: "DELETE" });
