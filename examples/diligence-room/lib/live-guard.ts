import { timingSafeEqual } from "node:crypto";
import { getAuthorizedSessionEmail, isGoogleAuthConfigured } from "./auth";

type EnvMap = Record<string, string | undefined>;

const lastAccepted = new Map<string, number>();

export function isTruthyEnv(value: string | undefined): boolean {
  if (!value) return false;
  const normalized = value.trim().toLowerCase();
  return normalized === "1" || normalized === "true" || normalized === "yes";
}

export function isLiveTokenRequired(env: EnvMap = process.env): boolean {
  return Boolean(env.DILIGENCE_LIVE_TOKEN?.trim());
}

/**
 * Whether anonymous visitors may trigger live campaigns or resets from the UI.
 * Local zero-config dev stays enabled unless read-only mode, a token, or Google auth is set.
 */
export function isLivePubliclyAllowed(env: EnvMap = process.env): boolean {
  if (isTruthyEnv(env.DILIGENCE_PUBLIC_READONLY)) return false;
  if (isLiveTokenRequired(env)) return false;
  if (isGoogleAuthConfigured(env)) return false;
  return true;
}

export type LiveAuthResult =
  | { ok: true }
  | { ok: false; status: 401 | 403; error: string };

/**
 * Guard live-mutating endpoints (`POST /api/campaign/start`, `/api/reset`, `/api/campaign`,
 * `/api/specialist`, `/api/redteam`, `/api/synthesis`).
 * Accepts either an allowlisted Google OAuth session cookie OR a matching `DILIGENCE_LIVE_TOKEN`
 * (via `x-diligence-token` header or request body `token`).
 */
export function authorizeLiveAction(
  req: Request,
  bodyToken?: string,
  env: EnvMap = process.env,
): LiveAuthResult {
  if (getAuthorizedSessionEmail(req, env)) {
    return { ok: true };
  }

  const expected = env.DILIGENCE_LIVE_TOKEN?.trim();
  if (expected) {
    const provided = (req.headers.get("x-diligence-token") ?? bodyToken ?? "").trim();
    const expectedBuf = Buffer.from(expected, "utf8");
    const providedBuf = Buffer.from(provided, "utf8");
    if (
      expectedBuf.length === providedBuf.length &&
      timingSafeEqual(expectedBuf, providedBuf)
    ) {
      return { ok: true };
    }
  }

  if (expected || isGoogleAuthConfigured(env)) {
    return {
      ok: false,
      status: 401,
      error: "Sign in with an allowlisted Google account or provide a valid demo access token to run live. Use the canned replay (default) or run locally.",
    };
  }

  if (isTruthyEnv(env.DILIGENCE_PUBLIC_READONLY)) {
    return {
      ok: false,
      status: 403,
      error: "Live runs and resets are disabled on the public demo. Use the instant golden replay or run locally with your own keys.",
    };
  }

  return { ok: true };
}

export type LiveCooldownResult =
  | { ok: true }
  | { ok: false; status: 429; retryAfterSeconds: number; error: string };

/**
 * Per-instance cooldown guard keyed by `(action, roomId)` so repeated live runs or resets
 * cannot clobber the shared demo room or spike LLM spend.
 */
export function checkLiveCooldown(
  roomId: string,
  action: "start" | "reset",
  now: number = Date.now(),
  env: EnvMap = process.env,
): LiveCooldownResult {
  const cooldownMs = Number(env.DILIGENCE_LIVE_COOLDOWN_MS ?? 0);
  if (!Number.isFinite(cooldownMs) || cooldownMs <= 0) {
    return { ok: true };
  }

  const key = `${action}:${roomId.trim().toLowerCase()}`;
  const last = lastAccepted.get(key);
  if (last !== undefined && now - last < cooldownMs) {
    const retryAfterSeconds = Math.max(1, Math.ceil((cooldownMs - (now - last)) / 1000));
    return {
      ok: false,
      status: 429,
      retryAfterSeconds,
      error: `Live ${action} is cooling down on this room. Try again in ${retryAfterSeconds}s or use the canned replay.`,
    };
  }

  lastAccepted.set(key, now);
  return { ok: true };
}

/** Clear in-memory cooldown state (intended for unit tests). */
export function resetLiveCooldowns(): void {
  lastAccepted.clear();
}
