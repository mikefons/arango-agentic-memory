import { createHash, createHmac, randomBytes, timingSafeEqual } from "node:crypto";

type EnvMap = Record<string, string | undefined>;
type TokenPurpose = "session" | "oauth_state";

export const SESSION_COOKIE = "diligence_session";
export const OAUTH_STATE_COOKIE = "diligence_oauth_state";

const SESSION_TTL_SEC = 60 * 60 * 24 * 7; // 7 days
const OAUTH_STATE_TTL_SEC = 600; // 10 minutes

export function parseAllowedEmails(env: EnvMap = process.env): Set<string> {
  const raw = env.DILIGENCE_ALLOWED_EMAILS ?? "";
  const emails = raw
    .split(",")
    .map((e) => e.trim().toLowerCase())
    .filter(Boolean);
  return new Set(emails);
}

export function isEmailAllowed(
  email: string | null | undefined,
  env: EnvMap = process.env,
): boolean {
  if (!email) return false;
  return parseAllowedEmails(env).has(email.trim().toLowerCase());
}

export function getAuthSigningSecret(env: EnvMap = process.env): string | null {
  const secret = env.DILIGENCE_AUTH_SECRET?.trim() || env.DILIGENCE_LIVE_TOKEN?.trim();
  return secret || null;
}

export function isGoogleAuthConfigured(env: EnvMap = process.env): boolean {
  return (
    Boolean(env.GOOGLE_CLIENT_ID?.trim()) &&
    Boolean(env.GOOGLE_CLIENT_SECRET?.trim()) &&
    Boolean(getAuthSigningSecret(env)) &&
    parseAllowedEmails(env).size > 0
  );
}

export function getRequestOrigin(req: Request, env: EnvMap = process.env): string {
  const configured = env.DILIGENCE_BASE_URL?.trim();
  if (configured) return configured.replace(/\/+$/, "");

  const forwardedHost = req.headers.get("x-forwarded-host")?.split(",")[0]?.trim();
  if (forwardedHost) {
    const proto = req.headers.get("x-forwarded-proto")?.split(",")[0]?.trim() || "https";
    return `${proto}://${forwardedHost}`;
  }

  return new URL(req.url).origin;
}

export function isSecureOrigin(origin: string): boolean {
  return origin.startsWith("https://");
}

export function parseCookie(cookieHeader: string | null, name: string): string | null {
  if (!cookieHeader) return null;
  for (const part of cookieHeader.split(";")) {
    const trimmed = part.trim();
    const eq = trimmed.indexOf("=");
    if (eq <= 0) continue;
    const key = trimmed.slice(0, eq).trim();
    if (key !== name) continue;
    const rawVal = trimmed.slice(eq + 1).trim();
    try {
      return decodeURIComponent(rawVal);
    } catch {
      return rawVal;
    }
  }
  return null;
}

export function formatSetCookie(
  name: string,
  value: string,
  opts: { maxAge: number; path: string; secure: boolean },
): string {
  const attrs = [
    `${name}=${value}`,
    `Path=${opts.path}`,
    `Max-Age=${opts.maxAge}`,
    "HttpOnly",
    "SameSite=Lax",
  ];
  if (opts.secure) attrs.push("Secure");
  return attrs.join("; ");
}

function deriveKey(purpose: TokenPurpose, secret: string): Buffer {
  return createHash("sha256").update(`diligence:${purpose}:${secret}`, "utf8").digest();
}

export function signPayload(purpose: TokenPurpose, payload: object, secret: string): string {
  const body = Buffer.from(JSON.stringify(payload), "utf8").toString("base64url");
  const sig = createHmac("sha256", deriveKey(purpose, secret)).update(body, "utf8").digest("base64url");
  return `${body}.${sig}`;
}

export function verifyPayload<T>(
  purpose: TokenPurpose,
  token: string,
  secret: string,
): T | null {
  const dot = token.indexOf(".");
  if (dot <= 0 || dot !== token.lastIndexOf(".")) return null;
  const body = token.slice(0, dot);
  const sig = token.slice(dot + 1);
  if (!body || !sig) return null;

  const expected = createHmac("sha256", deriveKey(purpose, secret)).update(body, "utf8").digest();
  let provided: Buffer;
  try {
    provided = Buffer.from(sig, "base64url");
  } catch {
    return null;
  }
  if (expected.length !== provided.length || !timingSafeEqual(expected, provided)) {
    return null;
  }

  try {
    return JSON.parse(Buffer.from(body, "base64url").toString("utf8")) as T;
  } catch {
    return null;
  }
}

export function createSessionCookie(
  email: string,
  opts: { secure: boolean; nowSec?: number },
  env: EnvMap = process.env,
): string {
  const secret = getAuthSigningSecret(env);
  if (!secret) throw new Error("DILIGENCE_AUTH_SECRET or DILIGENCE_LIVE_TOKEN is required");
  const nowSec = opts.nowSec ?? Math.floor(Date.now() / 1000);
  const token = signPayload(
    "session",
    { email: email.trim().toLowerCase(), exp: nowSec + SESSION_TTL_SEC },
    secret,
  );
  return formatSetCookie(SESSION_COOKIE, token, {
    maxAge: SESSION_TTL_SEC,
    path: "/",
    secure: opts.secure,
  });
}

export function clearSessionCookie(secure: boolean): string {
  return formatSetCookie(SESSION_COOKIE, "", {
    maxAge: 0,
    path: "/",
    secure,
  });
}

/**
 * Returns the verified, currently allowlisted email from the signed session cookie, or null.
 * Re-checks `DILIGENCE_ALLOWED_EMAILS` on every request so removing an address revokes access
 * immediately without waiting for cookie expiry.
 */
export function getAuthorizedSessionEmail(
  req: Request,
  env: EnvMap = process.env,
  nowSec: number = Math.floor(Date.now() / 1000),
): string | null {
  const secret = getAuthSigningSecret(env);
  if (!secret || parseAllowedEmails(env).size === 0) return null;

  const raw = parseCookie(req.headers.get("cookie"), SESSION_COOKIE);
  if (!raw) return null;

  const payload = verifyPayload<{ email?: unknown; exp?: unknown }>("session", raw, secret);
  if (!payload) return null;
  if (typeof payload.email !== "string" || typeof payload.exp !== "number") return null;
  if (payload.exp <= nowSec) return null;
  if (!isEmailAllowed(payload.email, env)) return null;

  return payload.email.trim().toLowerCase();
}

export function createPkcePair(): { codeVerifier: string; codeChallenge: string } {
  const codeVerifier = randomBytes(32).toString("base64url");
  const codeChallenge = createHash("sha256").update(codeVerifier, "ascii").digest("base64url");
  return { codeVerifier, codeChallenge };
}

export function createOAuthState(
  opts: { secure: boolean; nowSec?: number },
  env: EnvMap = process.env,
): { state: string; codeChallenge: string; setCookie: string } {
  const secret = getAuthSigningSecret(env);
  if (!secret) throw new Error("DILIGENCE_AUTH_SECRET or DILIGENCE_LIVE_TOKEN is required");
  const nowSec = opts.nowSec ?? Math.floor(Date.now() / 1000);
  const state = randomBytes(24).toString("base64url");
  const { codeVerifier, codeChallenge } = createPkcePair();
  const token = signPayload(
    "oauth_state",
    { state, codeVerifier, exp: nowSec + OAUTH_STATE_TTL_SEC },
    secret,
  );
  return {
    state,
    codeChallenge,
    setCookie: formatSetCookie(OAUTH_STATE_COOKIE, token, {
      maxAge: OAUTH_STATE_TTL_SEC,
      path: "/api/auth",
      secure: opts.secure,
    }),
  };
}

export function verifyOAuthState(
  req: Request,
  returnedState: string,
  env: EnvMap = process.env,
  nowSec: number = Math.floor(Date.now() / 1000),
): { codeVerifier: string } | null {
  const secret = getAuthSigningSecret(env);
  if (!secret || !returnedState) return null;

  const raw = parseCookie(req.headers.get("cookie"), OAUTH_STATE_COOKIE);
  if (!raw) return null;

  const payload = verifyPayload<{ state?: unknown; codeVerifier?: unknown; exp?: unknown }>(
    "oauth_state",
    raw,
    secret,
  );
  if (!payload) return null;
  if (
    typeof payload.state !== "string" ||
    typeof payload.codeVerifier !== "string" ||
    typeof payload.exp !== "number"
  ) {
    return null;
  }
  if (payload.exp <= nowSec) return null;

  const expectedBuf = Buffer.from(payload.state, "utf8");
  const providedBuf = Buffer.from(returnedState, "utf8");
  if (expectedBuf.length !== providedBuf.length || !timingSafeEqual(expectedBuf, providedBuf)) {
    return null;
  }

  return { codeVerifier: payload.codeVerifier };
}

export function clearOAuthStateCookie(secure: boolean): string {
  return formatSetCookie(OAUTH_STATE_COOKIE, "", {
    maxAge: 0,
    path: "/api/auth",
    secure,
  });
}
