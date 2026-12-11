// Run: deno test --allow-env supabase/functions/mute-show/
import { handleRequest, verifyMuteToken } from "./index.ts";

const secret = "test-secret-only-for-unit-tests-1234567890";
const now = 1_800_000_000;
const encoder = new TextEncoder();

function base64Url(bytes: Uint8Array): string {
  return btoa(String.fromCharCode(...bytes)).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");
}

async function sign(claims: Record<string, unknown>): Promise<string> {
  const payload = base64Url(encoder.encode(JSON.stringify(claims)));
  const key = await crypto.subtle.importKey(
    "raw", encoder.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"],
  );
  const signature = new Uint8Array(await crypto.subtle.sign("HMAC", key, encoder.encode(payload)));
  return `${payload}.${base64Url(signature)}`;
}

const claims = {
  action: "mute-show",
  id: "11111111-1111-4111-8111-111111111111",
  recipient: "22222222-2222-4222-8222-222222222222",
  version: 1,
  site: "houseseats",
  show: "987",
  exp: now + 86400,
};

function assert(condition: unknown, message: string): void {
  if (!condition) throw new Error(message);
}

Deno.test("a token without a generation is still valid (buttons already on phones)", async () => {
  const verified = await verifyMuteToken(await sign(claims), secret, now);
  assert(verified && verified.generation === undefined, "legacy token rejected");
});

Deno.test("a token carries its listing generation", async () => {
  const verified = await verifyMuteToken(await sign({ ...claims, generation: 3 }), secret, now);
  assert(verified?.generation === 3, "generation claim lost");
});

Deno.test("an invalid generation claim is rejected", async () => {
  for (const generation of [0, -1, 1.5, "2", null, 2147483648]) {
    assert(
      await verifyMuteToken(await sign({ ...claims, generation }), secret, now) === null,
      `accepted generation ${JSON.stringify(generation)}`,
    );
  }
});

async function post(token: string): Promise<{ status: number; rpc: Record<string, unknown> | null }> {
  let rpc: Record<string, unknown> | null = null;
  const realFetch = globalThis.fetch;
  Deno.env.set("NOTIFICATION_MUTE_SECRET", secret);
  Deno.env.set("SUPABASE_URL", "https://example.invalid");
  Deno.env.set("SUPABASE_SERVICE_ROLE_KEY", "service-key-for-tests");
  globalThis.fetch = (_url, init) => {
    rpc = JSON.parse(String((init as RequestInit).body));
    return Promise.resolve(new Response("true", { status: 200 }));
  };
  try {
    const response = await handleRequest(
      new Request("https://example.invalid/mute-show", { method: "POST", body: JSON.stringify({ token }) }),
    );
    return { status: response.status, rpc };
  } finally {
    globalThis.fetch = realFetch;
  }
}

Deno.test("the generation reaches the database, and legacy tokens keep the original call shape", async () => {
  const exp = Math.floor(Date.now() / 1000) + 3600;
  const withGeneration = await post(await sign({ ...claims, exp, generation: 2 }));
  assert(withGeneration.status === 204, "not accepted");
  assert(withGeneration.rpc?.p_generation === 2, "generation not forwarded");
  const legacy = await post(await sign({ ...claims, exp }));
  assert(legacy.status === 204, "legacy token not accepted");
  assert(legacy.rpc !== null && !("p_generation" in legacy.rpc), "legacy call gained a parameter");
});

Deno.test("a database refusal (a stale button) is a rejection", async () => {
  const realFetch = globalThis.fetch;
  Deno.env.set("NOTIFICATION_MUTE_SECRET", secret);
  Deno.env.set("SUPABASE_URL", "https://example.invalid");
  Deno.env.set("SUPABASE_SERVICE_ROLE_KEY", "service-key-for-tests");
  globalThis.fetch = () => Promise.resolve(new Response("false", { status: 200 }));
  try {
    const exp = Math.floor(Date.now() / 1000) + 3600;
    const response = await handleRequest(new Request("https://example.invalid/mute-show", {
      method: "POST", body: JSON.stringify({ token: await sign({ ...claims, exp, generation: 1 }) }),
    }));
    assert(response.status === 403, `expected 403, got ${response.status}`);
  } finally {
    globalThis.fetch = realFetch;
  }
});
