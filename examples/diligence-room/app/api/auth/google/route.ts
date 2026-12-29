import {
  createOAuthState,
  getRequestOrigin,
  isGoogleAuthConfigured,
  isSecureOrigin,
} from "@/lib/auth";

export const dynamic = "force-dynamic";

export async function GET(req: Request): Promise<Response> {
  if (!isGoogleAuthConfigured()) {
    return Response.json({ error: "Google sign-in is not configured." }, { status: 503 });
  }

  const origin = getRequestOrigin(req);
  const redirectUri = `${origin}/api/auth/google/callback`;
  const { state, codeChallenge, setCookie } = createOAuthState({
    secure: isSecureOrigin(origin),
  });

  const authUrl = new URL("https://accounts.google.com/o/oauth2/v2/auth");
  authUrl.searchParams.set("client_id", process.env.GOOGLE_CLIENT_ID!.trim());
  authUrl.searchParams.set("redirect_uri", redirectUri);
  authUrl.searchParams.set("response_type", "code");
  authUrl.searchParams.set("scope", "openid email");
  authUrl.searchParams.set("state", state);
  authUrl.searchParams.set("code_challenge", codeChallenge);
  authUrl.searchParams.set("code_challenge_method", "S256");
  authUrl.searchParams.set("prompt", "select_account");

  return new Response(null, {
    status: 302,
    headers: {
      location: authUrl.toString(),
      "set-cookie": setCookie,
    },
  });
}
