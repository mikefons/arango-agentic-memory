import { afterEach, describe, expect, test, vi } from "vitest";

import * as core from "../lib/core";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("failed core calls are logged", () => {
  test("an error status names the route, not the query", async () => {
    vi.stubGlobal("fetch", async () => new Response("{}", { status: 401 }));
    const log = vi.spyOn(console, "error").mockImplementation(() => undefined);
    await expect(core.memoryGraph("secret-tenant")).rejects.toThrow();
    expect(log.mock.calls).toEqual([["memory core call failed: /v1/graph status=401"]]);
  });

  test("an unreachable core is logged even when health swallows it", async () => {
    vi.stubGlobal("fetch", async () => {
      throw new TypeError("fetch failed", { cause: { code: "ENOTFOUND" } });
    });
    const log = vi.spyOn(console, "error").mockImplementation(() => undefined);
    expect(await core.health()).toBe(false);
    expect(log.mock.calls).toEqual([
      ["memory core call failed: /health error=TypeError code=ENOTFOUND"],
    ]);
  });
});
