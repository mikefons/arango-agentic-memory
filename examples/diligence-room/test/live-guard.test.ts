import { afterEach, describe, expect, it } from "vitest";
import {
  authorizeLiveAction,
  checkLiveCooldown,
  isLivePubliclyAllowed,
  isLiveTokenRequired,
  isTruthyEnv,
  resetLiveCooldowns,
} from "../lib/live-guard";

function makeReq(headers?: Record<string, string>): Request {
  return new Request("https://example.test/api/campaign/start", {
    method: "POST",
    headers,
  });
}

afterEach(() => {
  resetLiveCooldowns();
});

describe("isTruthyEnv", () => {
  it("recognizes truthy flags case-insensitively", () => {
    expect(isTruthyEnv("1")).toBe(true);
    expect(isTruthyEnv("true")).toBe(true);
    expect(isTruthyEnv(" YES ")).toBe(true);
    expect(isTruthyEnv("0")).toBe(false);
    expect(isTruthyEnv("false")).toBe(false);
    expect(isTruthyEnv(undefined)).toBe(false);
  });
});

describe("authorizeLiveAction", () => {
  it("allows live actions by default in local dev", () => {
    const env = {};
    expect(isLivePubliclyAllowed(env)).toBe(true);
    expect(isLiveTokenRequired(env)).toBe(false);
    expect(authorizeLiveAction(makeReq(), undefined, env)).toEqual({ ok: true });
  });

  it("blocks anonymous live actions with 403 in public read-only mode", () => {
    const env = { DILIGENCE_PUBLIC_READONLY: "1" };
    expect(isLivePubliclyAllowed(env)).toBe(false);
    expect(isLiveTokenRequired(env)).toBe(false);
    const res = authorizeLiveAction(makeReq(), undefined, env);
    expect(res.ok).toBe(false);
    if (!res.ok) expect(res.status).toBe(403);
  });

  it("requires matching token with 401 when DILIGENCE_LIVE_TOKEN is set", () => {
    const env = { DILIGENCE_LIVE_TOKEN: "secret-123" };
    expect(isLivePubliclyAllowed(env)).toBe(false);
    expect(isLiveTokenRequired(env)).toBe(true);

    const missing = authorizeLiveAction(makeReq(), undefined, env);
    expect(missing.ok).toBe(false);
    if (!missing.ok) expect(missing.status).toBe(401);

    const wrong = authorizeLiveAction(makeReq({ "x-diligence-token": "wrong" }), undefined, env);
    expect(wrong.ok).toBe(false);
    if (!wrong.ok) expect(wrong.status).toBe(401);

    const headerOk = authorizeLiveAction(
      makeReq({ "x-diligence-token": "secret-123" }),
      undefined,
      env,
    );
    expect(headerOk).toEqual({ ok: true });

    const bodyOk = authorizeLiveAction(makeReq(), "secret-123", env);
    expect(bodyOk).toEqual({ ok: true });

    const readonlyWithToken = authorizeLiveAction(
      makeReq({ "x-diligence-token": "secret-123" }),
      undefined,
      { DILIGENCE_PUBLIC_READONLY: "1", DILIGENCE_LIVE_TOKEN: "secret-123" },
    );
    expect(readonlyWithToken).toEqual({ ok: true });
  });
});

describe("checkLiveCooldown", () => {
  it("disables cooldown when unset or zero", () => {
    expect(checkLiveCooldown("northwind", "start", 1000, {})).toEqual({ ok: true });
    expect(checkLiveCooldown("northwind", "start", 1001, { DILIGENCE_LIVE_COOLDOWN_MS: "0" })).toEqual({
      ok: true,
    });
  });

  it("returns 429 with Retry-After within the window and isolates action/room", () => {
    const env = { DILIGENCE_LIVE_COOLDOWN_MS: "60000" };
    expect(checkLiveCooldown("northwind", "start", 1_000, env)).toEqual({ ok: true });

    const blocked = checkLiveCooldown("northwind", "start", 16_000, env);
    expect(blocked.ok).toBe(false);
    if (!blocked.ok) {
      expect(blocked.status).toBe(429);
      expect(blocked.retryAfterSeconds).toBe(45);
    }

    expect(checkLiveCooldown("northwind", "reset", 16_000, env)).toEqual({ ok: true });
    expect(checkLiveCooldown("acme", "start", 16_000, env)).toEqual({ ok: true });
    expect(checkLiveCooldown("northwind", "start", 61_000, env)).toEqual({ ok: true });
  });
});
