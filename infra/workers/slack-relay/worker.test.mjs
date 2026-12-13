import test from "node:test";
import assert from "node:assert/strict";
import worker from "./worker.js";

const VALID_KEY = "test-relay-key-0123456789abcdef0123456789";
const VALID_WEBHOOK = "https://hooks.slack.com/test-path";
const VALID_ENV = {
  SLACK_WEBHOOK_URL: VALID_WEBHOOK,
  RELAY_KEY: VALID_KEY,
};

function makeRequest(path, options = {}) {
  return new Request(`https://example.invalid${path}`, options);
}

async function withMockFetch(mockImpl, fn) {
  const originalFetch = globalThis.fetch;
  globalThis.fetch = mockImpl;
  try {
    await fn();
  } finally {
    globalThis.fetch = originalFetch;
  }
}

test("鍵が合う POST は text だけを Slack に渡し 204 を返す", async () => {
  const calls = [];
  await withMockFetch(
    async (url, init) => {
      calls.push({ url, init });
      return new Response("ok", { status: 200 });
    },
    async () => {
      const req = makeRequest("/notify", {
        method: "POST",
        headers: {
          Authorization: `Bearer ${VALID_KEY}`,
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ text: "hello from prod" }),
      });

      const res = await worker.fetch(req, VALID_ENV);
      assert.equal(res.status, 204);
      assert.equal(await res.text(), "");

      assert.equal(calls.length, 1);
      assert.equal(calls[0].url, VALID_WEBHOOK);
      assert.equal(calls[0].init.method, "POST");
      assert.equal(calls[0].init.headers["Content-Type"], "application/json");
      assert.equal(calls[0].init.redirect, "manual");
      assert.ok(calls[0].init.signal instanceof AbortSignal);
      assert.deepEqual(JSON.parse(calls[0].init.body), { text: "hello from prod" });
    }
  );
});

test("鍵が違う・ない・長さが違う POST は Slack に何も送らず 401 を返す", async () => {
  let called = 0;
  await withMockFetch(
    async () => {
      called += 1;
      return new Response("ok", { status: 200 });
    },
    async () => {
      const headersList = [
        {},
        { Authorization: `Bearer ${VALID_KEY.slice(0, -1)}X` },
        { Authorization: `Bearer ${VALID_KEY}extra` },
        { Authorization: "Bearer short" },
        { Authorization: `Basic ${VALID_KEY}` },
      ];

      for (const headers of headersList) {
        const req = makeRequest("/notify", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            ...headers,
          },
          body: JSON.stringify({ text: "hello" }),
        });

        const res = await worker.fetch(req, VALID_ENV);
        assert.equal(res.status, 401);
      }

      assert.equal(called, 0);
    }
  );
});

test("/notify でない道は 404・POST でないメソッドは 405 を返し Slack に何も送らない", async () => {
  let called = 0;
  await withMockFetch(
    async () => {
      called += 1;
      return new Response("ok", { status: 200 });
    },
    async () => {
      for (const path of ["/", "/notify/", "/other"]) {
        const req = makeRequest(path, {
          method: "POST",
          headers: { Authorization: `Bearer ${VALID_KEY}` },
          body: JSON.stringify({ text: "hello" }),
        });
        const res = await worker.fetch(req, VALID_ENV);
        assert.equal(res.status, 404);
      }

      for (const method of ["GET", "PUT", "DELETE", "HEAD"]) {
        const req = makeRequest("/notify", {
          method,
          headers: { Authorization: `Bearer ${VALID_KEY}` },
        });
        const res = await worker.fetch(req, VALID_ENV);
        assert.equal(res.status, 405);
      }

      assert.equal(called, 0);
    }
  );
});

test("secret がない・鍵が短い・Webhook の URL が Slack のものでないときは 500 を返し Slack に何も送らない", async () => {
  let called = 0;
  await withMockFetch(
    async () => {
      called += 1;
      return new Response("ok", { status: 200 });
    },
    async () => {
      const badEnvs = [
        {},
        { SLACK_WEBHOOK_URL: "", RELAY_KEY: VALID_KEY },
        { SLACK_WEBHOOK_URL: VALID_WEBHOOK, RELAY_KEY: "" },
        { SLACK_WEBHOOK_URL: VALID_WEBHOOK, RELAY_KEY: "a".repeat(31) },
        { SLACK_WEBHOOK_URL: "https://example.com/webhook", RELAY_KEY: VALID_KEY },
        { SLACK_WEBHOOK_URL: "http://hooks.slack.com/test-path", RELAY_KEY: VALID_KEY },
      ];

      for (const env of badEnvs) {
        const req = makeRequest("/notify", {
          method: "POST",
          headers: { Authorization: `Bearer ${VALID_KEY}` },
          body: JSON.stringify({ text: "hello" }),
        });
        const res = await worker.fetch(req, env);
        assert.equal(res.status, 500);
      }

      assert.equal(called, 0);
    }
  );
});

test("不正な本文は 400・大きすぎる本文は 413 を返し Slack に何も送らない", async () => {
  let called = 0;
  await withMockFetch(
    async () => {
      called += 1;
      return new Response("ok", { status: 200 });
    },
    async () => {
      const badBodies = [
        "not json",
        "",
        "null",
        "[]",
        JSON.stringify({}),
        JSON.stringify({ text: 123 }),
        JSON.stringify({ text: "" }),
        JSON.stringify({ text: "   \n\t  " }),
        JSON.stringify({ text: "a".repeat(4001) }),
        JSON.stringify({ text: "hello", channel: "#general" }),
      ];

      for (const body of badBodies) {
        const req = makeRequest("/notify", {
          method: "POST",
          headers: {
            Authorization: `Bearer ${VALID_KEY}`,
            "Content-Type": "application/json",
          },
          body,
        });
        const res = await worker.fetch(req, VALID_ENV);
        assert.equal(res.status, 400);
      }

      // Content-Length が 16384 を超える場合
      const reqByHeader = makeRequest("/notify", {
        method: "POST",
        headers: {
          Authorization: `Bearer ${VALID_KEY}`,
          "Content-Type": "application/json",
          "Content-Length": "16385",
        },
        body: JSON.stringify({ text: "hello" }),
      });
      assert.equal((await worker.fetch(reqByHeader, VALID_ENV)).status, 413);

      // 実本文が 16384 バイトを超える場合（マルチバイト文字を含む）
      const largeBody = JSON.stringify({ text: "あ".repeat(6000) });
      assert.ok(new TextEncoder().encode(largeBody).byteLength > 16384);
      const reqByBody = makeRequest("/notify", {
        method: "POST",
        headers: {
          Authorization: `Bearer ${VALID_KEY}`,
          "Content-Type": "application/json",
        },
        body: largeBody,
      });
      assert.equal((await worker.fetch(reqByBody, VALID_ENV)).status, 413);

      assert.equal(called, 0);
    }
  );
});

test("Slack が 200 でない応答を返すか例外を投げると 502 を返す", async () => {
  for (const status of [302, 400, 429, 500]) {
    await withMockFetch(
      async () => new Response("slack error body", { status }),
      async () => {
        const req = makeRequest("/notify", {
          method: "POST",
          headers: { Authorization: `Bearer ${VALID_KEY}` },
          body: JSON.stringify({ text: "hello" }),
        });
        const res = await worker.fetch(req, VALID_ENV);
        assert.equal(res.status, 502);
      }
    );
  }

  await withMockFetch(
    async () => {
      throw new Error("network timeout");
    },
    async () => {
      const req = makeRequest("/notify", {
        method: "POST",
        headers: { Authorization: `Bearer ${VALID_KEY}` },
        body: JSON.stringify({ text: "hello" }),
      });
      const res = await worker.fetch(req, VALID_ENV);
      assert.equal(res.status, 502);
    }
  );
});

test("どの応答の本文にも鍵と Webhook の URL が入っていない", async () => {
  await withMockFetch(
    async () => new Response(`leak ${VALID_KEY} ${VALID_WEBHOOK}`, { status: 500 }),
    async () => {
      const cases = [
        [makeRequest("/wrong", { method: "POST" }), VALID_ENV],
        [makeRequest("/notify", { method: "GET" }), VALID_ENV],
        [
          makeRequest("/notify", {
            method: "POST",
            headers: { Authorization: `Bearer ${VALID_KEY}` },
            body: JSON.stringify({ text: "hello" }),
          }),
          { SLACK_WEBHOOK_URL: VALID_WEBHOOK, RELAY_KEY: "short" },
        ],
        [
          makeRequest("/notify", {
            method: "POST",
            headers: { Authorization: "Bearer wrong" },
            body: JSON.stringify({ text: "hello" }),
          }),
          VALID_ENV,
        ],
        [
          makeRequest("/notify", {
            method: "POST",
            headers: {
              Authorization: `Bearer ${VALID_KEY}`,
              "Content-Length": "20000",
            },
            body: JSON.stringify({ text: "hello" }),
          }),
          VALID_ENV,
        ],
        [
          makeRequest("/notify", {
            method: "POST",
            headers: { Authorization: `Bearer ${VALID_KEY}` },
            body: "{",
          }),
          VALID_ENV,
        ],
        [
          makeRequest("/notify", {
            method: "POST",
            headers: { Authorization: `Bearer ${VALID_KEY}` },
            body: JSON.stringify({ text: "hello" }),
          }),
          VALID_ENV,
        ],
      ];

      for (const [req, env] of cases) {
        const res = await worker.fetch(req, env);
        const body = await res.text();
        assert.ok(!body.includes(VALID_KEY));
        assert.ok(!body.includes(VALID_WEBHOOK));
        assert.ok(!body.includes("leak"));
      }
    }
  );
});
