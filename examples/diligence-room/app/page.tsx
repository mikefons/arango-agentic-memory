"use client";

import { useCallback, useEffect, useState } from "react";
import { EvidenceGraph } from "@/components/EvidenceGraph";
import { AgentRail } from "@/components/AgentRail";
import { Pipeline } from "@/components/Pipeline";
import { ContradictionFeed } from "@/components/ContradictionFeed";
import { Narration } from "@/components/Narration";
import { MemoPanel } from "@/components/MemoPanel";
import { MemoReadyNotice } from "@/components/MemoReadyNotice";
import { WhyStrip } from "@/components/WhySharedMemory";
import { memoNoticeVisible } from "@/lib/campaign-state";
import { RECOMMENDATION } from "@/lib/memo-export";
import { useCampaign } from "@/components/useCampaign";

type CoreState = "checking" | "online" | "offline";

// The room the live campaign writes to. Must match the core key's tenant (`room:<id>`)
// when the core enforces auth — see README "Actually driving the core live".
const ROOM_ID = process.env.NEXT_PUBLIC_DILIGENCE_ROOM ?? "northwind";

export default function WarRoom() {
  const [core, setCore] = useState<CoreState>("checking");
  const [active, setActive] = useState<number | null>(null);
  const [memoOpen, setMemoOpen] = useState(false);
  const [noticeDismissed, setNoticeDismissed] = useState(false);
  // Opening the memo (from the notice, the verdict pill or the callout strip) also retires the notice.
  const openMemo = () => {
    setMemoOpen(true);
    setNoticeDismissed(true);
  };
  const [live, setLive] = useState(false);
  const [liveEnabled, setLiveEnabled] = useState(false);
  const [authConfigured, setAuthConfigured] = useState(false);
  const [userEmail, setUserEmail] = useState<string | null>(null);
  const [authNotice, setAuthNotice] = useState<string | null>(null);
  const [resetting, setResetting] = useState(false);
  const [resetNonce, setResetNonce] = useState(0);
  const { state, start } = useCampaign();

  // A run re-opened from its URL is a live one, so its graph must be too.
  // Also consume any `?auth=` status left by the Google OAuth callback.
  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    if (params.has("runId")) setLive(true);
    const authStatus = params.get("auth");
    if (authStatus) {
      const reason = params.get("reason");
      if (authStatus === "unauthorized") {
        setAuthNotice(
          "That Google account is not on the live-demo allowlist — you can still run the instant replay.",
        );
      } else if (authStatus === "denied") {
        setAuthNotice(
          reason
            ? `Google sign-in was denied (${reason}).`
            : "Google sign-in was cancelled or denied.",
        );
      } else if (authStatus === "invalid_state") {
        setAuthNotice(
          "Google sign-in state check failed (cookie missing or expired). Reload https://diligence-room.vercel.app and try again.",
        );
      } else if (authStatus === "token_error") {
        setAuthNotice(
          reason
            ? `Google token exchange failed (${reason}) — check GOOGLE_CLIENT_SECRET and redirect URI in Vercel.`
            : "Google token exchange failed — check GOOGLE_CLIENT_SECRET and redirect URI in Vercel.",
        );
      } else if (authStatus === "userinfo_error") {
        setAuthNotice("Could not fetch Google account profile after sign-in. Try again.");
      } else if (authStatus === "error") {
        setAuthNotice("Google sign-in did not complete. Try again or run the instant replay.");
      }
      params.delete("auth");
      params.delete("reason");
      const next = params.toString();
      history.replaceState(null, "", next ? `${window.location.pathname}?${next}` : window.location.pathname);
    }
  }, []);

  // Clear the Room's shared memory so a live run starts clean (tenant-scoped, safe to repeat).
  const handleReset = async () => {
    setResetting(true);
    try {
      const res = await fetch("/api/reset", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ roomId: ROOM_ID }),
      });
      if (res.ok) setResetNonce((n) => n + 1); // reload the (now-empty) live graph
    } finally {
      setResetting(false);
    }
  };

  // Drop the cross-highlight + close the memo whenever a new run starts.
  useEffect(() => {
    if (state.run === "running") {
      setActive(null);
      setMemoOpen(false);
      setNoticeDismissed(false);
    }
  }, [state.run]);

  // The memo does not open by itself: it is a slide-over that would cover the contradiction feed
  // the viewer may still be reading. A "memo ready" notice (below) lets them open it when ready.

  const checkHealth = useCallback(async (isAlive?: () => boolean) => {
    try {
      const res = await fetch("/api/health", { cache: "no-store" });
      const body = (await res.json()) as {
        ok?: boolean;
        liveEnabled?: boolean;
        authConfigured?: boolean;
        userEmail?: string | null;
      };
      if (isAlive && !isAlive()) return;
      const enabled = Boolean(body.ok && (body.liveEnabled ?? true));
      setCore(body.ok ? "online" : "offline");
      setLiveEnabled(enabled);
      setAuthConfigured(Boolean(body.authConfigured));
      setUserEmail(body.userEmail ?? null);
      if (!enabled && !new URLSearchParams(window.location.search).has("runId")) {
        setLive(false);
      }
    } catch {
      if (isAlive && !isAlive()) return;
      setCore("offline");
      setLiveEnabled(false);
    }
  }, []);

  useEffect(() => {
    let alive = true;
    void checkHealth(() => alive);
    const t = setInterval(() => void checkHealth(() => alive), 10_000);
    return () => {
      alive = false;
      clearInterval(t);
    };
  }, [checkHealth]);

  const handleLogout = async () => {
    try {
      await fetch("/api/auth/logout", { method: "POST" });
    } finally {
      setUserEmail(null);
      setLive(false);
      setLiveEnabled(false);
      void checkHealth();
    }
  };

  const running = state.run === "running";
  const runLabel = running
    ? "running…"
    : state.run === "done"
      ? "↻ replay"
      : state.run === "error"
        ? "↻ retry"
        : "▶ run campaign";

  return (
    <main className="war-room">
      <header className="wr-header">
        <div className="wr-brand">
          <span className="wr-kicker">Multi-agent due diligence · shared memory · arango-agentic-memory</span>
          <div className="wr-title-row">
            <h1 className="wr-title">The Due-Diligence Room</h1>
            {/* A new tab, so opening it never drops a run in progress. */}
            <a className="wr-how" href="/how-it-works" target="_blank" rel="noopener">
              How it works
            </a>
          </div>
        </div>
        <div className="wr-case">
          <span className="wr-q">Should we invest in <b>Northwind Robotics</b>?</span>
          {state.memo && (
            <button
              className={`wr-verdict wr-verdict-${RECOMMENDATION[state.memo.recommendation].tone}`}
              onClick={openMemo}
            >
              <span className="wr-verdict-dot" />
              {RECOMMENDATION[state.memo.recommendation].label}
              <span className="wr-verdict-more">· view memo</span>
            </button>
          )}
          {core === "online" && liveEnabled && (
            <>
              <button
                className="wr-reset"
                onClick={handleReset}
                disabled={running || resetting}
                title={`Clear ${ROOM_ID}'s shared memory so a live run starts clean`}
              >
                {resetting ? "resetting…" : "⌫ reset room"}
              </button>
              <label className="wr-live" title="Run the real agents against the core">
                <input type="checkbox" checked={live} onChange={(e) => setLive(e.target.checked)} disabled={running} />
                live
              </label>
            </>
          )}
          {core === "online" && authConfigured && (
            userEmail ? (
              <button
                className="wr-auth"
                onClick={handleLogout}
                disabled={running}
                title={`Signed in as ${userEmail} — click to sign out`}
              >
                sign out
              </button>
            ) : (
              <a
                className="wr-auth"
                href="/api/auth/google"
                title="Sign in with an allowlisted Google account to unlock live runs"
              >
                sign in
              </a>
            )
          )}
          <button
            className="wr-run"
            onClick={() => start(live ? { canned: false, roomId: ROOM_ID } : { canned: true })}
            disabled={running}
          >
            {runLabel}
          </button>
          <span className={`wr-core wr-core-${core === "online" ? "ok" : core === "offline" ? "down" : "wait"}`}>
            <span className="wr-dot" /> {core === "online" ? "core online" : core === "offline" ? "canned" : "…"}
          </span>
        </div>
      </header>

      {authNotice && (
        <div className="wr-auth-banner" role="status">
          <span>{authNotice}</span>
          <button type="button" onClick={() => setAuthNotice(null)} aria-label="Dismiss notice">
            ×
          </button>
        </div>
      )}

      <Pipeline state={state} />
      <Narration state={state} />

      <section className="wr-main">
        <aside className="wr-side">
          <AgentRail state={state} />
        </aside>
        <div className="wr-stage">
          <div className="wr-stage-head">
            <span className="wr-stage-title">Evidence graph</span>
            <span className="wr-stage-sub">what the deal team knows — entities, relationships, belief</span>
          </div>
          <EvidenceGraph
            canned={!live}
            roomId={live ? ROOM_ID : undefined}
            refreshKey={`${state.run}:${resetNonce}`}
            polling={live && running}
            activeDispute={active === null ? null : (state.disputes[active] ?? null)}
          />
        </div>
        <aside className="wr-right">
          <ContradictionFeed
            disputes={state.disputes}
            activeIndex={active}
            onHover={setActive}
            running={state.run === "running"}
          />
        </aside>
      </section>

      {state.run === "done" && state.memo && <WhyStrip onOpen={openMemo} />}

      {state.memo && memoNoticeVisible(state, memoOpen, noticeDismissed) && (
        <MemoReadyNotice
          memo={state.memo}
          onOpen={openMemo}
          onDismiss={() => setNoticeDismissed(true)}
        />
      )}

      {memoOpen && state.memo && <MemoPanel memo={state.memo} onClose={() => setMemoOpen(false)} />}
    </main>
  );
}
