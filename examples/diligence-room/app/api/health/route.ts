import { getAuthorizedSessionEmail, isGoogleAuthConfigured } from "@/lib/auth";
import { health } from "@/lib/core";
import { isLivePubliclyAllowed, isLiveTokenRequired } from "@/lib/live-guard";

export const dynamic = "force-dynamic";

export async function GET(req: Request) {
  const ok = await health();
  const userEmail = getAuthorizedSessionEmail(req);
  const authConfigured = isGoogleAuthConfigured();
  const liveEnabled = isLivePubliclyAllowed() || Boolean(userEmail);
  return Response.json(
    {
      ok,
      liveEnabled,
      liveTokenRequired: isLiveTokenRequired(),
      authConfigured,
      userEmail,
    },
    { status: ok ? 200 : 503 },
  );
}
