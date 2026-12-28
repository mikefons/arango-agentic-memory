import { afterEach, describe, expect, it, vi } from "vitest";
import {
  flushDetail,
  gatherClaims,
  health,
  normalizeCoreUrl,
  resetRoom,
  roomTenant,
  storeClaim,
  storeClaims,
  teamBriefing,
} from "../lib/core";

describe("normalizeCoreUrl", () => {
  it("strips trailing slashes so paths never double up", () => {
    expect(normalizeCoreUrl("http://127.0.0.1:8080/")).toBe("http://127.0.0.1:8080");
    expect(normalizeCoreUrl("http://127.0.0.1:8080///")).toBe("http://127.0.0.1:8080");
    expect(normalizeCoreUrl("https://core.example.com")).toBe("https://core.example.com");
  });
});

describe("roomTenant", () => {
  it("namespaces every Room under room:<slug>", () => {
    expect(roomTenant("Northwind Robotics")).toBe("room:northwind-robotics");
    expect(roomTenant("acme_2026")).toBe("room:acme_2026");
    expect(roomTenant("  Weird / Name!! ")).toBe("room:weird-name");
  });

  it("falls back to a safe slug for empty input", () => {
    expect(roomTenant("   ")).toBe("room:untitled");
  });
});

describe("resetRoom", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("permanently deletes only the Room's own tenant via /v1/forget with write scope", async () => {
    const fetchMock = vi.fn((_url: string | URL | Request, _init?: RequestInit) =>
      Promise.resolve(
        new Response(JSON.stringify({ status: "forgotten", counts: { memories: 11 } }), {
          status: 200,
          headers: { "content-type": "application/json" },
        }),
      ),
    );
    vi.stubGlobal("fetch", fetchMock);

    const res = await resetRoom("Northwind Robotics");

    expect(res).toEqual({ status: "forgotten", counts: { memories: 11 } });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toMatch(/\/v1\/forget$/);
    expect(init?.method).toBe("POST");
    const body = JSON.parse(init?.body as string);
    expect(body.tenant_id).toBe("room:northwind-robotics"); // never a bare tenant / another demo
    expect(body.access_level).toBe("write");
  });
});

describe("teamBriefing", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  /** Stub the core's two reads (`GET /v1/memories` + `POST /v1/prime`). */
  function stubCore(disputes: string[], primed: string) {
    const seen: {
      memoriesUrl?: URL;
      prime?: { ctx: { read_agent_ids: string[] }; opts: { k: number } };
    } = {};
    vi.stubGlobal("fetch", async (url: string | URL | Request, init?: RequestInit) => {
      const parsed = new URL(String(url));
      if (parsed.pathname.endsWith("/v1/memories")) {
        seen.memoriesUrl = parsed;
        const memories = disputes.map((text, i) => ({
          id: `d${i}`,
          text,
          agent_id: "redteam",
          type: "episodic",
          pinned: true,
        }));
        return Response.json({ memories });
      }
      seen.prime = JSON.parse(init?.body as string);
      return Response.json({ context: primed });
    });
    return seen;
  }

  it("puts every dispute ahead of the primed findings", async () => {
    // One the token budget would have cut: 40 disputes are far over prime's share.
    const disputes = Array.from({ length: 40 }, (_, i) => `RED-TEAM dispute ${i} ${"x".repeat(400)}`);
    stubCore(disputes, "## Relevant history\n- ARR: $5.2M");

    const briefing = await teamBriefing("northwind", "Invest?");

    expect(briefing.disputes).toBe(40);
    for (const d of disputes) expect(briefing.context).toContain(`- ${d}`);
    expect(briefing.context.indexOf("## Red-team disputes")).toBe(0);
    expect(briefing.context.endsWith("\n\n## Relevant history\n- ARR: $5.2M")).toBe(true);
  });

  it("lists redteam disputes via /v1/memories without duplicating them in prime", async () => {
    const seen = stubCore(["RED-TEAM dispute"], "history");
    await teamBriefing("northwind", "Invest?");
    expect(seen.memoriesUrl?.searchParams.get("tenant_id")).toBe("room:northwind");
    expect(seen.memoriesUrl?.searchParams.getAll("agent_ids")).toEqual(["redteam"]);
    expect(seen.prime?.ctx.read_agent_ids).not.toContain("redteam");
    expect(seen.prime?.ctx.read_agent_ids).toContain("technical");
  });

  it("is empty when the Room is, so the memo step can refuse to invent one", async () => {
    stubCore([], "");
    expect(await teamBriefing("northwind", "Invest?")).toEqual({ context: "", disputes: 0 });
  });
});

describe("gatherClaims", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("lists all four specialists' claims in one GET /v1/memories call without a keyword query", async () => {
    const urls: URL[] = [];
    vi.stubGlobal("fetch", async (url: string | URL | Request) => {
      urls.push(new URL(String(url)));
      return Response.json({
        memories: [
          { id: "m1", text: "ARR is $5.2M", agent_id: "financial", event_time: "2026-03-10" },
          { id: "m2", text: "Vertex lawsuit filed", agent_id: "legal" },
          { id: "m3", text: "Uptime 99.1%", agent_id: "technical" },
          { id: "m4", text: "Orion Retail channel", agent_id: "market" },
        ],
      });
    });

    const claims = await gatherClaims("Northwind Robotics");

    expect(urls).toHaveLength(1);
    expect(urls[0].pathname).toMatch(/\/v1\/memories$/);
    expect(urls[0].searchParams.get("tenant_id")).toBe("room:northwind-robotics");
    expect(urls[0].searchParams.getAll("agent_ids")).toEqual([
      "financial",
      "legal",
      "technical",
      "market",
    ]);
    expect(claims).toEqual([
      { text: "ARR is $5.2M", agent_id: "financial", event_time: "2026-03-10" },
      { text: "Vertex lawsuit filed", agent_id: "legal" },
      { text: "Uptime 99.1%", agent_id: "technical" },
      { text: "Orion Retail channel", agent_id: "market" },
    ]);
  });
});

describe("storeClaim", () => {
  const claim = {
    subject: "Northwind",
    predicate: "ARR",
    value: "$5.2M",
    source: "audit",
    source_reliability: 0.9,
  };
  const hang = "hang" as const;

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  /** Answer each request in turn: a status, or never (until its deadline, made short here). */
  function stubCore(answers: (number | typeof hang)[]) {
    const sent: string[] = [];
    const deadlines: number[] = [];
    vi.spyOn(console, "error").mockImplementation(() => undefined);
    vi.spyOn(console, "warn").mockImplementation(() => undefined);
    vi.spyOn(AbortSignal, "timeout").mockImplementation((ms) => {
      deadlines.push(ms);
      const controller = new AbortController();
      setTimeout(() => controller.abort(new DOMException("deadline", "TimeoutError")), 5);
      return controller.signal;
    });
    vi.stubGlobal("fetch", (_url: string | URL | Request, init?: RequestInit) => {
      const answer = answers[sent.length] ?? 200;
      sent.push(init?.body as string);
      if (answer !== hang) return Promise.resolve(Response.json({}, { status: answer }));
      return new Promise((_resolve, reject) => {
        init?.signal?.addEventListener("abort", () => reject(init.signal?.reason));
      });
    });
    return { sent, deadlines };
  }

  it("sends a queued write that got no answer once more, unchanged", async () => {
    const { sent, deadlines } = stubCore([hang, 200]);
    await storeClaim("northwind", "redteam", claim, { sync: false });
    expect(sent).toHaveLength(2);
    expect(sent[1]).toBe(sent[0]); // the core drops a repeat only if the content is the same
    expect(deadlines[0]).toBe(10_000);
  });

  it("keeps a conclusion as a note, and mines only a claim for entities", async () => {
    const { sent } = stubCore([200, 200]);
    await storeClaim("northwind", "redteam", claim, { sync: false, note: true });
    await storeClaim("northwind", "financial", { ...claim, as_of: "2026-03-10" }, { sync: false });
    const parsed = sent.map((body) => JSON.parse(body) as { pin: boolean; event_time?: string });
    expect(parsed.map((b) => b.pin)).toEqual([true, false]);
    expect(parsed[0].event_time).toBeUndefined();
    expect(parsed[1].event_time).toBe("2026-03-10");
  });

  it("gives up after the second attempt", async () => {
    const { sent } = stubCore([hang, hang]);
    await expect(storeClaim("northwind", "redteam", claim, { sync: false })).rejects.toThrow("timeout");
    expect(sent).toHaveLength(2);
  });

  it("does not repeat a write the core refused, nor a slow sync one", async () => {
    const refused = stubCore([403]);
    await expect(storeClaim("northwind", "redteam", claim, { sync: false })).rejects.toThrow("403");
    expect(refused.sent).toHaveLength(1);

    const slow = stubCore([hang]);
    await expect(storeClaim("northwind", "redteam", claim, { sync: true })).rejects.toThrow("timeout");
    expect(slow.sent).toHaveLength(1);
  });
});

describe("storeClaims", () => {
  const claims = [
    {
      subject: "Northwind ARR",
      predicate: "reported",
      value: "$5.2M",
      source: "Brayton & Kell LLP",
      source_reliability: 0.95,
      as_of: "2026-03-10",
    },
    {
      subject: "Northwind churn",
      predicate: "reported",
      value: "11%",
      source: "CRM export",
      source_reliability: 0.9,
    },
  ];

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("sends a single /v1/store_many request with event_time, reliability, and pin", async () => {
    const calls: { url: string; body: Record<string, unknown> }[] = [];
    vi.stubGlobal("fetch", async (url: string | URL | Request, init?: RequestInit) => {
      calls.push({ url: String(url), body: JSON.parse(init?.body as string) });
      return Response.json({
        status: "queued",
        count: 2,
        episode_ids: ["e1", "e2"],
        memory_ids: ["e1-mem", "e2-mem"],
      });
    });

    const res = await storeClaims("Northwind Robotics", "financial", claims, { sync: false });

    expect(calls).toHaveLength(1);
    expect(calls[0].url).toMatch(/\/v1\/store_many$/);
    expect(calls[0].body.ctx).toEqual({
      tenant_id: "room:northwind-robotics",
      agent_id: "financial",
      access_level: "write",
    });
    expect(calls[0].body.sync).toBe(false);
    const items = calls[0].body.items as {
      content: string;
      source_reliability: number;
      event_time?: string;
      pin: boolean;
    }[];
    expect(items).toHaveLength(2);
    expect(items[0].event_time).toBe("2026-03-10");
    expect(items[0].source_reliability).toBe(0.95);
    expect(items[0].pin).toBe(false);
    expect(items[1].event_time).toBeUndefined();
    expect(res.count).toBe(2);
    expect(res.episode_ids).toEqual(["e1", "e2"]);
  });

  it("does not call the core when given an empty claim list", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    const res = await storeClaims("northwind", "financial", [], { sync: false });
    expect(fetchMock).not.toHaveBeenCalled();
    expect(res).toEqual({ status: "queued", count: 0, episode_ids: [], memory_ids: [] });
  });

  it("retries an unanswered async bulk write once with the exact same payload", async () => {
    const sent: string[] = [];
    vi.spyOn(console, "error").mockImplementation(() => undefined);
    vi.spyOn(console, "warn").mockImplementation(() => undefined);
    vi.spyOn(AbortSignal, "timeout").mockImplementation(() => {
      const controller = new AbortController();
      setTimeout(() => controller.abort(new DOMException("deadline", "TimeoutError")), 5);
      return controller.signal;
    });
    vi.stubGlobal("fetch", (_url: string | URL | Request, init?: RequestInit) => {
      sent.push(init?.body as string);
      if (sent.length === 1) {
        return new Promise((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () => reject(init.signal?.reason));
        });
      }
      return Promise.resolve(
        Response.json({ status: "queued", count: 2, episode_ids: ["a", "b"], memory_ids: ["a-mem", "b-mem"] }),
      );
    });

    const res = await storeClaims("northwind", "financial", claims, { sync: false });
    expect(sent).toHaveLength(2);
    expect(sent[1]).toBe(sent[0]);
    expect(res.count).toBe(2);
  });
});

describe("flushDetail", () => {
  it("reports a drained queue, or how many writes the barrier gave up on", () => {
    expect(flushDetail({ status: "flushed", pending: 0 })).toBe("drained");
    expect(flushDetail({ status: "timeout", pending: 42 })).toBe("timeout — 42 write(s) still queued");
  });
});

describe("failed core calls are logged", () => {
  it("names the route and status", async () => {
    vi.stubGlobal("fetch", async () => new Response("{}", { status: 503 }));
    const log = vi.spyOn(console, "error").mockImplementation(() => undefined);
    expect(await health()).toBe(false);
    expect(log).toHaveBeenCalledWith("memory core call failed: /health status=503");
    log.mockRestore();
    vi.unstubAllGlobals();
  });
});
