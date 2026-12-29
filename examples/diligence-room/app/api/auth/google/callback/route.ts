import {
  clearOAuthStateCookie,
  clearSessionCookie,
  createSessionCookie,
  getRequestOrigin,
  isEmailAllowed,
  isGoogleAuthConfigured,
  isSecureOrigin,
  verifyOAuthState,
} from "@/lib/auth";

export const dynamic = "force-dynamic";

export async function GET(req: Request): Promise<Response> {
  const origin = getRequestOrigin(req);
  const secure = isSecureOrigin(origin);
  const redirectUri = `${origin}/api/auth/google/callback`;

  const redirectHome = (status: string, extraCookies: string[] = []): Response => {
    const headers = new Headers({
      location: `${origin}/?auth=${encodeURIComponent(status)}`,
    });
    headers.append("set-cookie", clearOAuthStateCookie(secure));
    for (const cookie of extraCookies) {
      headers.append("set-cookie", cookie);
    }
    return new Response(null, { status: 302, headers });
  };

  if (!isGoogleAuthConfigured()) {
    return redirectHome("error");
  }

  const params = new URL(req.url).searchParams;
  const code = params.get("code");
  const state = params.get("state");
  const error = params.get("error");

  if (error || !code || !state) {
    return redirectHome("denied");
  }

  const verified = verifyOAuthState(req, state);
  if (!verified) {
    return redirectHome("invalid_state");
  }

  try {
    const tokenRes = await fetch("https://oauth2.googleapis.com/token", {
      method: "POST",
      headers: { "content-type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({
        code,
        client_id: process.env.GOOGLE_CLIENT_ID!.trim(),
        client_secret: process.env.GOOGLE_CLIENT_SECRET!.trim(),
        redirect_uri: redirectUri,
        grant_type: "authorization_code",
        code_verifier: verified.codeVerifier,
      }),
      cache: "no-store",
    });
    if (!tokenRes.ok) {
      return redirectHome("error");
    }

    const tokenBody = (await tokenRes.json()) as { access_token?: string };
    if (!tokenBody.access_token) {
      return redirectHome("error");
    }

    const userRes = await fetch("https://openidconnect.googleapis.com/v1/userinfo", {
      headers: { authorization: `Bearer ${tokenBody.access_token}` },
      cache: "no-store",
    });
    if (!userRes.ok) {
      return redirectHome("error");
    }

    const user = (await userRes.json()) as { email?: string; email_verified?: boolean };
    if (user.email_verified !== true || !isEmailAllowed(user.email)) {
      return redirectHome("unauthorized", [clearSessionCookie(secure)]);
    }

    return redirectHome("ok", [createSessionCookie(user.email!, { secure })]);
  } catch {
    return redirectHome("error");
  }
}
