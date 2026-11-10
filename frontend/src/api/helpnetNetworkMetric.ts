/** Optional, selected-interface SYSTEM operations; never part of generic repair. */
export type NetworkMetricOperation = "network.metric.set" | "network.metric.restore";
export type ActiveMetricStore = { automatic: "Enabled" | "Disabled"; metric: number };
export type MetricStore = ActiveMetricStore | { automatic: null; metric: null };
export type MetricOriginal = { active: ActiveMetricStore; persistent: MetricStore };
export type MetricInterface = MetricOriginal & {
  interface_guid: string; index: number; name: string; ipv4: string[]; fingerprint: string;
  change_id: string | null; original: MetricOriginal | null;
};
export type NetworkMetricInventory = { version: 1; interfaces: MetricInterface[] };
export type NetworkMetricIntent = {
  version: 1; interface_guid: string; address_family: "IPv4"; lan_server_ipv4: string;
  target_metric: 1; expected_fingerprint: string; change_id?: string;
};
export type NetworkMetricEvidence = MetricOriginal & {
  interface_guid: string; address_family: "IPv4"; action: "set" | "restore"; change_id?: string | null;
  fingerprint: string; status: "applied" | "already_applied" | "already_configured_not_adopted" | "restored";
};
