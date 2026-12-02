export type Theme = "dark" | "cursor" | "light" | "bw" | "graphite" | "cyber" | "glass" | "solar";

/** Picker metadata — single source of truth for the Settings → Тема UI.
 *  `swatch` is the accent colour shown on the chip; `dark` flags whether the
 *  theme uses a dark surface (drives a light/dark contrast dot on the swatch). */
export const THEMES: { id: Theme; label: string; swatch: string; dark: boolean }[] = [
  { id: "dark", label: "Тёмная", swatch: "#8b93f8", dark: true },
  { id: "cursor", label: "Cursor", swatch: "#4a9eff", dark: true },
  { id: "light", label: "Светлая", swatch: "#4a7aff", dark: false },
  { id: "bw", label: "Чёрно-белая", swatch: "#ffffff", dark: true },
  { id: "graphite", label: "Графит", swatch: "#b9bec6", dark: true },
  { id: "cyber", label: "Неон", swatch: "#00ff9f", dark: true },
  { id: "glass", label: "Стекло", swatch: "#c084fc", dark: true },
  { id: "solar", label: "Сепия", swatch: "#b58900", dark: false },
];

const KEY = "elira-theme";

const VALID = new Set<Theme>(THEMES.map((t) => t.id));

function isTheme(v: string | null): v is Theme {
  return v !== null && VALID.has(v as Theme);
}

export function getTheme(): Theme {
  try {
    const stored = localStorage.getItem(KEY);
    return isTheme(stored) ? stored : "dark";
  } catch {
    return "dark";
  }
}

export function applyTheme(t: Theme): void {
  document.documentElement.dataset.theme = t;
}

export function setTheme(t: Theme): void {
  try { localStorage.setItem(KEY, t); } catch { /* Keep this window usable when storage is unavailable. */ }
  applyTheme(t);
}

let listening = false;

/** Apply the persisted theme on startup (dark by default). */
export function initTheme(): void {
  applyTheme(getTheme());
  if (listening) return;
  listening = true;
  window.addEventListener("storage", (event) => {
    if (event.key !== KEY && event.key !== null) return;
    try {
      if (event.storageArea !== null && event.storageArea !== localStorage) return;
    } catch { return; }
    applyTheme(isTheme(event.newValue) ? event.newValue : "dark");
  });
}
