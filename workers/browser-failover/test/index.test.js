import test from "node:test";
import assert from "node:assert/strict";
import worker from "../src/index.js";

const request = (method = "POST", token = "secret", body = "{}") =>
  new Request("https://worker.example/", {
    method,
    headers: { "X-CF-Failover-Token": token, "Content-Type": "application/json" },
    body: method === "GET" ? undefined : body,
  });


test("fails closed when SHARED_TOKEN is not configured", async () => {
  const response = await worker.fetch(request(), {}, {});
  assert.equal(response.status, 503);
});

test("rejects unsupported methods before browser launch", async () => {
  const response = await worker.fetch(request("GET"), { SHARED_TOKEN: "secret" }, {});
  assert.equal(response.status, 405);
});

test("keeps edge browser disabled until its DNS can be pinned", async () => {
  const response = await worker.fetch(
    request("POST", "secret", JSON.stringify({ url: "https://93.184.216.34/" })),
    { SHARED_TOKEN: "secret" },
    {},
  );

  assert.equal(response.status, 503);
  assert.match((await response.json()).error, /disabled/i);
});

test("rejects missing and invalid tokens before browser launch", async () => {
  const env = { SHARED_TOKEN: "secret" };
  const missing = await worker.fetch(
    new Request("https://worker.example/", { method: "POST", body: "{}" }),
    env,
    {},
  );
  assert.equal(missing.status, 401);

  for (const badToken of ["", "wrong", "secre", "secret-too-long", "secr3t"]) {
    const response = await worker.fetch(request("POST", badToken), env, {});
    assert.equal(response.status, 401);
  }
});

test("rejects malformed JSON and non-HTTP URLs", async () => {
  const env = { SHARED_TOKEN: "secret" };
  const malformed = await worker.fetch(request("POST", "secret", "{"), env, {});
  assert.equal(malformed.status, 400);
  const unsupported = await worker.fetch(
    request("POST", "secret", JSON.stringify({ url: "file:///etc/passwd" })),
    env,
    {},
  );
  assert.equal(unsupported.status, 400);
});

test("blocks private, loopback, metadata, and special-purpose IPv4/IPv6 URLs before browser launch", async () => {
  const env = { SHARED_TOKEN: "secret" };
  const blockedUrls = [
    "http://127.0.0.1/",
    "http://2130706433/",
    "http://10.0.0.1/admin",
    "http://172.16.0.5/",
    "http://192.168.1.1/",
    "http://169.254.169.254/latest/meta-data/",
    "http://localhost:8002/health",
    "http://sub.localhost/",
    "http://metadata.google.internal/",
    "http://[::1]/",
    "http://[::ffff:127.0.0.1]/",
    "http://[fc00::1]/",
    "http://[fe80::1]/",
    "https://user:pass@example.com/",
  ];

  for (const url of blockedUrls) {
    const response = await worker.fetch(
      request("POST", "secret", JSON.stringify({ url })),
      env,
      {},
    );
    assert.equal(response.status, 400, `expected 400 for ${url}`);
    const data = await response.json();
    assert.equal(data.error, "blocked url", `expected blocked url for ${url}`);
  }
});
