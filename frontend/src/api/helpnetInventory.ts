/** Public, bounded inventory from the existing Windows maintenance module. All sizes are bytes. */
export type InventorySection<T> = {
  status: "available" | "partial" | "unavailable";
  collected_at: number;
  error_code: "provider_missing" | "access_denied" | "query_failed" | "timeout" | "size_limit" | null;
  truncated: boolean;
  total_count: number | null;
  rows: T[];
};
export type InventorySystem = { hostname: string | null; manufacturer: string | null; model: string | null; serial: string | null; domain: string | null; domain_joined: boolean | null };
export type InventoryOs = { caption: string | null; edition: string | null; version: string | null; build: string | null; ubr: number | null; display_version: string | null;
  architecture: string | null; installed_at: number | null; boot_at: number | null; uptime_seconds: number | null };
export type InventoryCpu = { name: string | null; manufacturer: string | null; socket: string | null; cores: number | null; threads: number | null; max_clock_mhz: number | null; current_clock_mhz: number | null };
export type InventoryMemory = { installed_bytes: number | null; total_visible_bytes: number | null; available_bytes: number | null; used_bytes: number | null };
export type InventoryMemoryModule = { slot: string | null; manufacturer: string | null; part_number: string | null; serial: string | null; type: string | null; speed_mhz: number | null; configured_speed_mhz: number | null; capacity_bytes: number | null };
export type InventoryBaseboard = { manufacturer: string | null; product: string | null; version: string | null; serial: string | null };
export type InventoryBios = { manufacturer: string | null; version: string | null; serial: string | null; released_at: number | null };
export type InventoryGpu = { name: string | null; processor: string | null; driver_version: string | null; memory_bytes: number | null; status: string | null };
export type InventoryPhysicalDisk = { index: number | null; model: string | null; serial: string | null; media_type: string | null; bus: string | null; size_bytes: number | null; status: string | null };
export type InventoryVolume = { name: string | null; mount: string | null; label: string | null; filesystem: string | null; capacity_bytes: number | null; used_bytes: number | null; free_bytes: number | null; status: string | null };
export type InventoryAdapter = { name: string | null; description: string | null; mac: string | null; addresses: string[]; link_speed_bps: number | null; status: string | null };
export type InventorySoftware = { name: string | null; version: string | null; publisher: string | null; install_date: string | null; architecture: "x86" | "x64" | "arm64" | "unknown" | null };
export type InventoryUpdate = { hotfix_id: string | null; description: string | null; installed_at: number | null };
export type InventoryAntivirus = { name: string | null; enabled: boolean | null; up_to_date: boolean | null; provider_state: number | null };
export type InventoryFirewall = { profile: string | null; enabled: boolean | null; default_inbound: string | null; default_outbound: string | null };
export type InventoryBitlocker = { mount: string | null; protection_status: string | null; volume_status: string | null; encryption_percentage: number | null };
export type ComputerInventory = {
  version: 1; collected_at: number;
  sections: {
    system: InventorySection<InventorySystem>; os: InventorySection<InventoryOs>; cpu: InventorySection<InventoryCpu>;
    memory: InventorySection<InventoryMemory>; memory_modules: InventorySection<InventoryMemoryModule>;
    baseboard: InventorySection<InventoryBaseboard>; bios: InventorySection<InventoryBios>; gpu: InventorySection<InventoryGpu>;
    physical_disks: InventorySection<InventoryPhysicalDisk>; volumes: InventorySection<InventoryVolume>; adapters: InventorySection<InventoryAdapter>;
    software: InventorySection<InventorySoftware>; updates: InventorySection<InventoryUpdate>; antivirus: InventorySection<InventoryAntivirus>;
    firewall: InventorySection<InventoryFirewall>; bitlocker: InventorySection<InventoryBitlocker>;
  };
};
