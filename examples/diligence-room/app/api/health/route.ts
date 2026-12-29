import { health } from "@/lib/core";
import { isLivePubliclyAllowed, isLiveTokenRequired } from "@/lib/live-guard";

export const dynamic = "force-dynamic";

export async function GET() {
  const ok = await health();
  return Response.json(
    {
      ok,
      liveEnabled: isLivePubliclyAllowed(),
      liveTokenRequired: isLiveTokenRequired(),
    },
    { status: ok ? 200 : 503 },
  );
}
