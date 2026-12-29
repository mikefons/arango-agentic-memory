import { describe, expect, it } from "vitest";
import {
  clearOAuthStateCookie,
  clearSessionCookie,
  createOAuthState,
  createSessionCookie,
  getAuthorizedSessionEmail,
  getRequestOrigin,
  isEmailAllowed,
  isGoogleAuthConfigured,
  parseAllowedEmails,
  verifyOAuthState,
} from "../lib/auth";

function cookieValue(setCookieHeader: string): string {
  return setCookieHeader.split(";", 1)[0]!;
}

const BASE_ENV = {
  GOOGLE_CLIENT_ID: "client-id.apps.googleusercontent.com",
  GOOGLE_CLIENT_SECRET: "client-secret",
  DILIGENCE_AUTH_SECRET: "super-secret-signing-key",
  DILIGENCE_ALLOWED_EMAILS: "Fonseca.Michael@gmail.com, other@example.com ",
};

describe("allowlist parsing", () => {
  it("parses comma-separated emails case-insensitively and ignores blanks", () => {
    const allowed = parseAllowedEmails({
      DILIGENCE_ALLOWED_EMAILS: "  Alice@Example.com , , bob@test.org ",
    });
    expect([...allowed]).toEqual(["alice@example.com", "bob@test.org"]);
    expect(isEmailAllowed("ALICE@example.com", { DILIGENCE_ALLOWED_EMAILS: "alice@example.com" })).toBe(true);
    expect(isEmailAllowed("evil@example.com", { DILIGENCE_ALLOWED_EMAILS: "alice@example.com" })).toBe(false);
    expect(isEmailAllowed(null, { DILIGENCE_ALLOWED_EMAILS: "alice@example.com" })).toBe(false);
  });
});

describe("isGoogleAuthConfigured", () => {
  it("requires client id, secret, signing secret (or live token fallback), and >=1 allowed email", () => {
    expect(isGoogleAuthConfigured(BASE_ENV)).toBe(true);
    expect(
      isGoogleAuthConfigured({
        ...BASE_ENV,
        DILIGENCE_AUTH_SECRET: undefined,
        DILIGENCE_LIVE_TOKEN: "fallback-token",
      }),
    ).toBe(true);
    expect(isGoogleAuthConfigured({ ...BASE_ENV, GOOGLE_CLIENT_ID: "" })).toBe(false);
    expect(isGoogleAuthConfigured({ ...BASE_ENV, GOOGLE_CLIENT_SECRET: undefined })).toBe(false);
    expect(
      isGoogleAuthConfigured({
        ...BASE_ENV,
        DILIGENCE_AUTH_SECRET: undefined,
        DILIGENCE_LIVE_TOKEN: undefined,
      }),
    ).toBe(false);
    expect(isGoogleAuthConfigured({ ...BASE_ENV, DILIGENCE_ALLOWED_EMAILS: " , " })).toBe(false);
  });
});

describe("session cookies", () => {
  it("accepts a valid allowlisted session cookie and normalizes email", () => {
    const nowSec = 1_700_000_000;
    const setCookie = createSessionCookie("Fonseca.Michael@gmail.com", { secure: true, nowSec }, BASE_ENV);
    expect(setCookie).toContain("HttpOnly");
    expect(setCookie).toContain("SameSite=Lax");
    expect(setCookie).toContain("Secure");

    const req = new Request("https://diligence-room.vercel.app/api/health", {
      headers: { cookie: cookieValue(setCookie) },
    });
    expect(getAuthorizedSessionEmail(req, BASE_ENV, nowSec + 60)).toBe("fonseca.michael@gmail.com");
  });

  it("rejects tampered, expired, and de-listed sessions immediately", () => {
    const nowSec = 1_700_000_000;
    const setCookie = createSessionCookie("fonseca.michael@gmail.com", { secure: true, nowSec }, BASE_ENV);
    const kv = cookieValue(setCookie);

    const tampered = new Request("https://diligence-room.vercel.app/api/health", {
      headers: { cookie: `${kv}x` },
    });
    expect(getAuthorizedSessionEmail(tampered, BASE_ENV, nowSec + 10)).toBeNull();

    const validReq = new Request("https://diligence-room.vercel.app/api/health", {
      headers: { cookie: kv },
    });
    expect(getAuthorizedSessionEmail(validReq, BASE_ENV, nowSec + 60 * 60 * 24 * 8)).toBeNull();

    // Removing the email from the allowlist immediately invalidates existing cookies.
    const revokedEnv = { ...BASE_ENV, DILIGENCE_ALLOWED_EMAILS: "someone-else@example.com" };
    expect(getAuthorizedSessionEmail(validReq, revokedEnv, nowSec + 10)).toBeNull();

    expect(clearSessionCookie(true)).toContain("Max-Age=0");
  });
});

describe("OAuth state and PKCE", () => {
  it("verifies matching state and returns the code verifier", () => {
    const nowSec = 1_700_000_000;
    const created = createOAuthState({ secure: true, nowSec }, BASE_ENV);
    const req = new Request("https://diligence-room.vercel.app/api/auth/google/callback", {
      headers: { cookie: cookieValue(created.setCookie) },
    });

    const verified = verifyOAuthState(req, created.state, BASE_ENV, nowSec + 30);
    expect(verified).not.toBeNull();
    expect(verified!.codeVerifier.length).toBeGreaterThan(20);

    expect(verifyOAuthState(req, "wrong-state", BASE_ENV, nowSec + 30)).toBeNull();
    expect(verifyOAuthState(req, created.state, BASE_ENV, nowSec + 601)).toBeNull();

    const tamperedReq = new Request("https://diligence-room.vercel.app/api/auth/google/callback", {
      headers: { cookie: `${cookieValue(created.setCookie)}z` },
    });
    expect(verifyOAuthState(tamperedReq, created.state, BASE_ENV, nowSec + 30)).toBeNull();
    expect(clearOAuthStateCookie(true)).toContain("Max-Age=0");
  });
});

describe("getRequestOrigin", () => {
  it("prefers DILIGENCE_BASE_URL, then forwarded headers, then request URL", () => {
    const req = new Request("http://internal:3000/api/auth/google", {
      headers: {
        "x-forwarded-proto": "https",
        "x-forwarded-host": "diligence-room.vercel.app",
      },
    });
    expect(getRequestOrigin(req, { DILIGENCE_BASE_URL: "https://custom.example.com/" })).toBe(
      "https://custom.example.com",
    );
    expect(getRequestOrigin(req, {})).toBe("https://diligence-room.vercel.app");

    const localReq = new Request("http://localhost:3001/api/auth/google");
    expect(getRequestOrigin(localReq, {})).toBe("http://localhost:3001");
  });
});
