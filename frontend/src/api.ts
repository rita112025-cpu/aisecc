/** Thin fetch wrapper: JSON in/out, Chinese error messages, no silent failures. */

const TOKEN_KEY = "aisecc-token";
const TOKEN_HEADER = "X-AISECC-Token";

function readStoredToken(): string | null {
  try {
    return sessionStorage.getItem(TOKEN_KEY);
  } catch {
    return null; // storage blocked (private mode): requests will get a 401 with a clear message
  }
}

/**
 * start.ps1 opens the browser at `/#t=<token>`. The fragment is never sent to the server; move the token
 * into sessionStorage and remove it from the address bar so it does not stay in history.
 */
export function captureTokenFromFragment(): void {
  const match = /[#&]t=([^&]+)/.exec(window.location.hash);
  if (!match) return;
  try {
    sessionStorage.setItem(TOKEN_KEY, decodeURIComponent(match[1]));
  } catch {
    // Without storage the token cannot be kept; the 401 message tells the user to restart via start.ps1.
  }
  window.history.replaceState(null, "", window.location.pathname + window.location.search);
}

export class ApiError extends Error {
  constructor(
    message: string,
    public readonly status: number,
    public readonly body: unknown,
  ) {
    super(message);
  }
}

function detailOf(body: unknown, status: number): string {
  if (body && typeof body === "object" && "detail" in body) {
    const d = (body as { detail: unknown }).detail;
    if (typeof d === "string") return d;
    if (Array.isArray(d)) {
      return d.map((e) => (e && typeof e === "object" && "msg" in e ? String(e.msg) : String(e))).join("；");
    }
  }
  if (status === 0) return "無法連線到後端服務，請確認已執行 start.ps1";
  if (status === 401) return "需要存取權杖：請使用 start.ps1 開啟本系統";
  return `請求失敗（HTTP ${status}）`;
}

export async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  const headers: Record<string, string> = {};
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const token = readStoredToken();
  if (token) headers[TOKEN_HEADER] = token;
  let res: Response;
  try {
    res = await fetch(`/api${path}`, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw new ApiError(detailOf(null, 0), 0, null);
  }
  if (res.status === 204) return undefined as T;
  const text = await res.text();
  let parsed: unknown = null;
  try {
    parsed = text ? JSON.parse(text) : null;
  } catch {
    parsed = text;
  }
  if (!res.ok) throw new ApiError(detailOf(parsed, res.status), res.status, parsed);
  return parsed as T;
}

export const api = {
  get: <T>(path: string) => request<T>("GET", path),
  post: <T>(path: string, body?: unknown) => request<T>("POST", path, body ?? {}),
  put: <T>(path: string, body: unknown) => request<T>("PUT", path, body),
  patch: <T>(path: string, body: unknown) => request<T>("PATCH", path, body),
  del: (path: string) => request<void>("DELETE", path),
};

/** Hex SHA-256 of a UTF-8 string (Web Crypto; 127.0.0.1 is a secure context). */
export async function sha256Hex(text: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, "0")).join("");
}

export function qs(params: Record<string, string | number | boolean | null | undefined>): string {
  const sp = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v !== undefined && v !== null && v !== "") sp.set(k, String(v));
  }
  const s = sp.toString();
  return s ? `?${s}` : "";
}
