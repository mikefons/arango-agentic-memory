/**
 * Run the whole due-diligence campaign for a Room in one call (DR-2):
 * dispatch specialists → flush → consolidate → red-team → flush → synthesis → memo.
 *
 * The orchestration lives in `runCampaign` as discrete, resumable steps; this route injects
 * the live (model + core) step functions. A Vercel Workflow would wrap each step as a durable
 * checkpoint — the sequence and step boundaries are already shaped for it.
 */

import { runCampaign } from "@/lib/campaign";
import { authorizeLiveAction } from "@/lib/live-guard";
import { specialists } from "@/lib/agents/specialists";
import {
  liveConsolidate,
  liveFlush,
  liveRedTeam,
  liveSpecialist,
  liveSynthesis,
} from "@/lib/agents/live";

export const dynamic = "force-dynamic";
export const maxDuration = 300;

export async function POST(req: Request) {
  const { roomId, token } = (await req.json().catch(() => ({}))) as {
    roomId?: string;
    token?: string;
  };
  const auth = authorizeLiveAction(req, token);
  if (!auth.ok) {
    return Response.json({ error: auth.error }, { status: auth.status });
  }
  if (!roomId) {
    return Response.json({ error: "roomId is required" }, { status: 400 });
  }

  const result = await runCampaign(
    { roomId, specialists: specialists() },
    {
      runSpecialist: (config) => liveSpecialist(roomId, config),
      flush: async () => void (await liveFlush(roomId)),
      consolidate: async () => {
        const outcome = await liveConsolidate(roomId);
        if (!outcome.ok) throw new Error(outcome.detail);
      },
      runRedTeam: () => liveRedTeam(roomId),
      runSynthesis: () => liveSynthesis(roomId),
    },
  );

  const ok = result.steps.every((s) => s.status !== "error");
  return Response.json(result, { status: ok ? 200 : 207 });
}
