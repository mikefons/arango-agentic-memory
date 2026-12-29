import { start } from "workflow/api";
import { authorizeLiveAction, checkLiveCooldown } from "@/lib/live-guard";
import { runCampaignWorkflow } from "@/lib/workflow/campaign-workflow";

export const dynamic = "force-dynamic";

/**
 * DR-6a (PoC) — trigger the durable campaign workflow and return its runId immediately.
 * The workflow then runs each phase as an independent durable step (no 300s function cap);
 * the client polls /api/campaign/status?runId=… for progress (DR-6b/c).
 */
export async function POST(req: Request): Promise<Response> {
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
  const cd = checkLiveCooldown(roomId, "start");
  if (!cd.ok) {
    return Response.json(
      { error: cd.error, retryAfterSeconds: cd.retryAfterSeconds },
      { status: 429, headers: { "retry-after": String(cd.retryAfterSeconds) } },
    );
  }
  const run = await start(runCampaignWorkflow, [roomId]);
  return Response.json({ runId: run.runId });
}
