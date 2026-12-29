import { clearSessionCookie, getRequestOrigin, isSecureOrigin } from "@/lib/auth";

export const dynamic = "force-dynamic";

export async function POST(req: Request): Promise<Response> {
  const secure = isSecureOrigin(getRequestOrigin(req));
  return Response.json(
    { ok: true },
    { headers: { "set-cookie": clearSessionCookie(secure) } },
  );
}
