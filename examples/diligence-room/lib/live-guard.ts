import { timingSafeEqual } from "node:crypto";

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
 * Local zero-config dev stays enabled unless read-only mode or an access token is set.
 */
export function isLivePubliclyAllowed(env: EnvMap = process.env): boolean {
  if (isTruthyEnv(env.DILIGENCE_PUBLIC_READONLY)) return false;
  if (isLiveTokenRequired(env)) return false;
  return true;
}

export type LiveAuthResult =
  | { ok: true }
  | { ok: false; status: 401 | 403; error: string };

/**
 * Guard live-mutating endpoints (`POST /api/campaign/start`, `POST /api/reset`).
 * When `DILIGENCE_LIVE_TOKEN` is set, callers must provide a matching token via
 * `x-diligence-token` or request body `token` (even if `DILIGENCE_PUBLIC_READONLY` is also set).
 */
export function authorizeLiveAction(
  req: Request,
  bodyToken?: string,
  env: EnvMap = process.env,
): LiveAuthResult {
  const expected = env.DILIGENCE_LIVE_TOKEN?.trim();
  if (expected) {
    const provided = (req.headers.get("x-diligence-token") ?? bodyToken ?? "").trim();
    const expectedBuf = Buffer.from(expected, "utf8");
    const providedBuf = Buffer.from(provided, "utf8");
    if (
      expectedBuf.length !== providedBuf.length ||
      !timingSafeEqual(expectedBuf, providedBuf)
    ) {
      return {
        ok: false,
        status: 401,
        error: "Live mode requires a valid demo access token. Use the canned replay (default) or run locally.",
      };
    }
    return { ok: true };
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
