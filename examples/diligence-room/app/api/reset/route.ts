import { resetRoom } from "@/lib/core";
import { authorizeLiveAction, checkLiveCooldown } from "@/lib/live-guard";

export const dynamic = "force-dynamic";

/**
 * Reset a Room's shared memory so a live campaign starts from a clean slate (tenant-scoped
 * permanent delete via the core's /v1/forget). Only ever affects `room:<id>` — safe to run between
 * live demos; never touches another demo's tenant or drops a collection.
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
  const cd = checkLiveCooldown(roomId, "reset");
  if (!cd.ok) {
    return Response.json(
      { error: cd.error, retryAfterSeconds: cd.retryAfterSeconds },
      { status: 429, headers: { "retry-after": String(cd.retryAfterSeconds) } },
    );
  }
  try {
    const result = await resetRoom(roomId);
    return Response.json(result);
  } catch (e) {
    return Response.json({ error: e instanceof Error ? e.message : String(e) }, { status: 502 });
  }
}
