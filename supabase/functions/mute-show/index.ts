const encoder = new TextEncoder();
const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function decodeBase64Url(value: string): Uint8Array<ArrayBuffer> {
  return Uint8Array.from(
    atob(value.replaceAll("-", "+").replaceAll("_", "/")),
    (character) => character.charCodeAt(0),
  );
}

export async function verifyMuteToken(token: string, secret: string, now: number) {
  if (token.length > 2048 || !/^[\w-]+\.[\w-]+$/.test(token)) return null;
  try {
    const [payload, signature] = token.split(".");
    const key = await crypto.subtle.importKey(
      "raw", encoder.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["verify"],
    );
    if (!await crypto.subtle.verify("HMAC", key, decodeBase64Url(signature), encoder.encode(payload))) {
      return null;
    }
    const claims = JSON.parse(new TextDecoder().decode(decodeBase64Url(payload)));
    if (claims.action !== "mute-show" || typeof claims.id !== "string" || !uuid.test(claims.id) ||
      typeof claims.recipient !== "string" || !uuid.test(claims.recipient) ||
      !Number.isSafeInteger(claims.version) || claims.version < 1 || claims.version > 2147483647 ||
      !["houseseats", "fillaseat"].includes(claims.site) ||
      typeof claims.show !== "string" || !/^\d{1,64}$/.test(claims.show) ||
      !Number.isSafeInteger(claims.exp) || claims.exp <= now || claims.exp > now + 7 * 86400) {
      return null;
    }
    // Optional: tokens minted before listing generations carry none, and the
    // database then accepts them only for listings that were never reused.
    if (claims.generation !== undefined &&
      (!Number.isSafeInteger(claims.generation) || claims.generation < 1 || claims.generation > 2147483647)) {
      return null;
    }
    return claims;
  } catch {
    return null;
  }
}

export async function handleRequest(request: Request): Promise<Response> {
  if (request.method !== "POST") {
    return new Response(null, { status: 405, headers: { Allow: "POST" } });
  }
  const secret = Deno.env.get("NOTIFICATION_MUTE_SECRET") ?? "";
  const url = Deno.env.get("SUPABASE_URL");
  const serviceKey = Deno.env.get("SUPABASE_SERVICE_ROLE_KEY");
  if (encoder.encode(secret).length < 32 || !url || !serviceKey) {
    return new Response(null, { status: 503 });
  }
  let token;
  try {
    token = (await request.json()).token;
  } catch {
    return new Response(null, { status: 400 });
  }
  if (typeof token !== "string") return new Response(null, { status: 400 });
  const claims = await verifyMuteToken(token, secret, Math.floor(Date.now() / 1000));
  if (!claims) return new Response(null, { status: 403 });
  try {
    const result = await fetch(`${url}/rest/v1/rpc/apply_notification_mute`, {
      method: "POST",
      headers: {
        apikey: serviceKey,
        Authorization: `Bearer ${serviceKey}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify({
        p_action: claims.id,
        p_recipient: claims.recipient,
        p_version: claims.version,
        p_site: claims.site,
        p_show_id: claims.show,
        p_expires_at: new Date(claims.exp * 1000).toISOString(),
        ...(claims.generation === undefined ? {} : { p_generation: claims.generation }),
      }),
      signal: AbortSignal.timeout(5000),
    });
    if (!result.ok) return new Response(null, { status: 503 });
    return new Response(null, { status: await result.json() === true ? 204 : 403 });
  } catch {
    return new Response(null, { status: 503 });
  }
}

if (import.meta.main) Deno.serve(handleRequest);
