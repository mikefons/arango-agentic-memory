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

function sanitizeCode(value: unknown): string | undefined {
  if (typeof value !== "string") return undefined;
  return /^[a-z0-9_-]{1,64}$/i.test(value) ? value : undefined;
}

export async function GET(req: Request): Promise<Response> {
  const origin = getRequestOrigin(req);
  const secure = isSecureOrigin(origin);
  const redirectUri = `${origin}/api/auth/google/callback`;

  const redirectHome = (
    status: string,
    extraCookies: string[] = [],
    reason?: string,
  ): Response => {
    const target = new URL(`${origin}/`);
    target.searchParams.set("auth", status);
    if (reason) target.searchParams.set("reason", reason);
    const headers = new Headers({ location: target.toString() });
    headers.append("set-cookie", clearOAuthStateCookie(secure));
    for (const cookie of extraCookies) {
      headers.append("set-cookie", cookie);
    }
    return new Response(null, { status: 302, headers });
  };

  if (!isGoogleAuthConfigured()) {
    console.error("[auth/google/callback] Google OAuth is not configured");
    return redirectHome("error");
  }

  const params = new URL(req.url).searchParams;
  const code = params.get("code");
  const state = params.get("state");
  const error = params.get("error");

  if (error || !code || !state) {
    const reason = sanitizeCode(error);
    console.error("[auth/google/callback] denied", {
      error: reason,
      hasCode: Boolean(code),
      hasState: Boolean(state),
    });
    return redirectHome("denied", [], reason);
  }

  const verified = verifyOAuthState(req, state);
  if (!verified) {
    console.error("[auth/google/callback] invalid_state", {
      hasCookie: Boolean(req.headers.get("cookie")?.includes("diligence_oauth_state=")),
    });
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
      }).toString(),
      cache: "no-store",
    });
    if (!tokenRes.ok) {
      const errBody = (await tokenRes.json().catch(() => null)) as { error?: unknown } | null;
      const reason = sanitizeCode(errBody?.error);
      console.error("[auth/google/callback] token exchange failed", {
        status: tokenRes.status,
        error: reason,
      });
      return redirectHome("token_error", [], reason);
    }

    const tokenBody = (await tokenRes.json()) as { access_token?: string };
    if (!tokenBody.access_token) {
      console.error("[auth/google/callback] missing access_token");
      return redirectHome("token_error", [], "missing_access_token");
    }

    const userRes = await fetch("https://openidconnect.googleapis.com/v1/userinfo", {
      headers: { authorization: `Bearer ${tokenBody.access_token}` },
      cache: "no-store",
    });
    if (!userRes.ok) {
      console.error("[auth/google/callback] userinfo failed", { status: userRes.status });
      return redirectHome("userinfo_error");
    }

    const user = (await userRes.json()) as { email?: string; email_verified?: boolean };
    if (user.email_verified !== true || !isEmailAllowed(user.email)) {
      console.error("[auth/google/callback] email not allowed", {
        emailVerified: user.email_verified === true,
      });
      return redirectHome("unauthorized", [clearSessionCookie(secure)]);
    }

    return redirectHome("ok", [createSessionCookie(user.email!, { secure })]);
  } catch (err) {
    console.error(
      "[auth/google/callback] unexpected error",
      err instanceof Error ? err.name : typeof err,
    );
    return redirectHome("error");
  }
}
