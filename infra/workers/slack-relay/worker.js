const MAX_BODY_BYTES = 16384;
const MAX_TEXT_LENGTH = 4000;
const MIN_RELAY_KEY_LENGTH = 32;
const SLACK_WEBHOOK_PREFIX = "https://hooks.slack.com/";
const SLACK_TIMEOUT_MS = 8000;

const encoder = new TextEncoder();
const decoder = new TextDecoder("utf-8", { fatal: true });

function jsonError(status, error, extraHeaders = {}) {
  return new Response(JSON.stringify({ error }), {
    status,
    headers: {
      "Content-Type": "application/json",
      ...extraHeaders,
    },
  });
}

function timingSafeEqualBytes(expected, actual) {
  if (
    typeof crypto !== "undefined" &&
    crypto.subtle &&
    typeof crypto.subtle.timingSafeEqual === "function"
  ) {
    if (expected.byteLength !== actual.byteLength) {
      return !crypto.subtle.timingSafeEqual(expected, expected);
    }
    return crypto.subtle.timingSafeEqual(expected, actual);
  }

  // crypto.subtle.timingSafeEqual は Cloudflare Workers 独自であり Node.js にはないため、
  // テスト環境（Node.js）で差し替えなしに動かすためのフォールバックを持つ。
  // 長さが違っても expected の全バイトを見て比較し、早期リターンを避ける。
  if (expected.byteLength !== actual.byteLength) {
    let diff = 1;
    for (let i = 0; i < expected.byteLength; i += 1) {
      diff |= expected[i] ^ expected[i];
    }
    return diff === 0;
  }

  let diff = 0;
  for (let i = 0; i < expected.byteLength; i += 1) {
    diff |= expected[i] ^ actual[i];
  }
  return diff === 0;
}

async function readBodyLimited(request, maxBytes) {
  if (!request.body) {
    return { tooLarge: false, bytes: new Uint8Array(0) };
  }

  const reader = request.body.getReader();
  const chunks = [];
  let total = 0;

  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) {
        break;
      }
      total += value.byteLength;
      if (total > maxBytes) {
        await reader.cancel();
        return { tooLarge: true, bytes: null };
      }
      chunks.push(value);
    }
  } finally {
    reader.releaseLock();
  }

  const merged = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    merged.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return { tooLarge: false, bytes: merged };
}

export default {
  async fetch(request, env) {
    // 1. パスの確認
    const url = new URL(request.url);
    if (url.pathname !== "/notify") {
      return jsonError(404, "not_found");
    }

    // 2. メソッドの確認
    if (request.method !== "POST") {
      return jsonError(405, "method_not_allowed", { Allow: "POST" });
    }

    // 3. secret の設定確認
    const webhookUrl =
      env && typeof env.SLACK_WEBHOOK_URL === "string" ? env.SLACK_WEBHOOK_URL : "";
    const relayKey = env && typeof env.RELAY_KEY === "string" ? env.RELAY_KEY : "";
    if (
      !webhookUrl ||
      !relayKey ||
      relayKey.length < MIN_RELAY_KEY_LENGTH ||
      !webhookUrl.startsWith(SLACK_WEBHOOK_PREFIX)
    ) {
      return jsonError(500, "misconfigured");
    }

    // 4. Bearer 認証の確認（定数時間比較）
    const authHeader = request.headers.get("Authorization") ?? "";
    const expectedAuthBytes = encoder.encode(`Bearer ${relayKey}`);
    const actualAuthBytes = encoder.encode(authHeader);
    if (!timingSafeEqualBytes(expectedAuthBytes, actualAuthBytes)) {
      return jsonError(401, "unauthorized");
    }

    // 5. 本文サイズの確認（Content-Length と実バイト数）
    const contentLengthHeader = request.headers.get("Content-Length");
    if (contentLengthHeader !== null) {
      const contentLength = Number(contentLengthHeader);
      if (Number.isFinite(contentLength) && contentLength > MAX_BODY_BYTES) {
        return jsonError(413, "payload_too_large");
      }
    }

    let bodyResult;
    try {
      bodyResult = await readBodyLimited(request, MAX_BODY_BYTES);
    } catch {
      return jsonError(400, "bad_request");
    }
    if (bodyResult.tooLarge) {
      return jsonError(413, "payload_too_large");
    }

    // 6. 本文 JSON と text フィールドの確認
    let rawBody;
    try {
      rawBody = decoder.decode(bodyResult.bytes);
    } catch {
      return jsonError(400, "bad_request");
    }

    let payload;
    try {
      payload = JSON.parse(rawBody);
    } catch {
      return jsonError(400, "bad_request");
    }

    if (payload === null || typeof payload !== "object" || Array.isArray(payload)) {
      return jsonError(400, "bad_request");
    }

    const keys = Object.keys(payload);
    if (keys.length !== 1 || keys[0] !== "text") {
      return jsonError(400, "bad_request");
    }

    const { text } = payload;
    if (typeof text !== "string" || text.trim().length === 0 || text.length > MAX_TEXT_LENGTH) {
      return jsonError(400, "bad_request");
    }

    // 7. Slack への転送（リトライは送る側で行う）
    try {
      const slackResponse = await fetch(webhookUrl, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ text }),
        redirect: "manual",
        signal: AbortSignal.timeout(SLACK_TIMEOUT_MS),
      });

      if (slackResponse.body && typeof slackResponse.body.cancel === "function") {
        await slackResponse.body.cancel().catch(() => {});
      }

      if (slackResponse.status === 200) {
        return new Response(null, { status: 204 });
      }
      return jsonError(502, "upstream_error");
    } catch {
      return jsonError(502, "upstream_error");
    }
  },
};
