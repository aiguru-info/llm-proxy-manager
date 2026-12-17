/**
 * Runtime URL-prefix detection for path-relative deployment (v3.0.16).
 *
 * The SPA can be served at any URL prefix — `/llm-proxy2/`,
 * `/llm-proxy2-smoke/`, or any future stage — without rebuilding the
 * frontend bundle. This works by detecting the prefix at runtime from
 * the actual `<script src>` of the loaded JS module instead of relying
 * on Vite's build-time `base`.
 *
 * Used by:
 *   - `BrowserRouter basename={...}` in App.tsx (so route matching works
 *     regardless of mount path)
 *   - `api/client.ts` BASE prefix (so `/api/...` calls go to the right
 *     container)
 *
 * Companion change: `vite.config.ts` is now `base: './'` so emitted
 * `index.html` references assets via relative URLs that resolve to
 * whatever path served the page.
 */
export function getBasePath(): string {
  // Cache after first call so we read the DOM once.
  if (typeof _cached === "string") return _cached;

  // An absolute bundle URL identifies the asset mount directly.
  try {
    const fromScripts = pathFromScriptSrc();
    if (fromScripts !== null) {
      _cached = fromScripts;
      return _cached;
    }
  } catch {
    /* fall through */
  }

  // Relative bundles and the dev server use the dashboard route.
  _cached = pathFromLocation();
  return _cached;
}

let _cached: string | null = null;

function pathFromScriptSrc(): string | null {
  if (typeof document === "undefined") return null;
  const scripts = Array.from(document.getElementsByTagName("script"));
  for (const s of scripts) {
    // A relative bundle URL resolves against the current page. On a deep link
    // it can say /admin/assets even though the app is mounted above /admin.
    const raw = s.getAttribute("src");
    if (!raw) continue;
    const src = s.src;
    if (!src) continue;
    // Vite-built bundle scripts live at <prefix>/assets/index-XXX.js
    const idx = src.indexOf("/assets/");
    if (idx <= 0) continue;
    try {
      const u = new URL(src);
      const dirIdx = u.pathname.indexOf("/assets/");
      if (dirIdx <= 0) continue;
      // Trim any trailing slash; basename expects no trailing slash.
      const prefix = u.pathname.substring(0, dirIdx);
      if (!raw.startsWith("/") && !/^[a-z][a-z0-9+.-]*:/i.test(raw)) {
        const routePrefix = pathFromLocation();
        if (prefix.startsWith(routePrefix + "/")) return routePrefix;
      }
      return prefix;
    } catch {
      continue;
    }
  }
  return null;
}

function pathFromLocation(): string {
  if (typeof window === "undefined") return "";
  const path = window.location.pathname.replace(/\/+$/, "");
  // Match the complete route suffix. A mount prefix can itself contain
  // a route name, and /admin/compliance must match before /compliance.
  const KNOWN_ROUTES = [
    "/admin/compliance",
    "/admin/mcp",
    "/admin/integration",
    "/providers",
    "/routing",
    "/keys",
    "/users",
    "/cluster",
    "/metrics",
    "/activity",
    "/settings",
    "/compliance",
    "/login",
    "/reset-password",
  ];
  const route = KNOWN_ROUTES.find(route => path.endsWith(route));
  return route ? path.slice(0, -route.length) : path.replace(/\/index\.html$/, "");
}
