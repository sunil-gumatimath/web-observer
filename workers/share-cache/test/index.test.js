import test from "node:test";
import assert from "node:assert/strict";
import worker from "../src/index.js";

const makeRequest = (path, host = "public.example", headers = {}) =>
  new Request(`https://${host}${path}`, { headers });

test("passes through when cache host is unset or mismatched", async (t) => {
  const originalFetch = globalThis.fetch;
  let calls = 0;
  globalThis.fetch = async (request) => {
    calls += 1;
    return new Response(new URL(request.url).pathname);
  };
  t.after(() => {
    globalThis.fetch = originalFetch;
  });

  for (const env of [{}, { CACHE_HOST: "other.example" }]) {
    const response = await worker.fetch(makeRequest("/share/id"), env, {});
    assert.equal(response.status, 200);
    assert.equal(await response.text(), "/share/id");
  }
  assert.equal(calls, 2);
});

test("does not cache responses that set cookies", async (t) => {
  const originalFetch = globalThis.fetch;
  const originalCaches = globalThis.caches;
  let puts = 0;
  globalThis.fetch = async () =>
    new Response("private", {
      headers: { "Set-Cookie": "session=user-secret" },
    });
  globalThis.caches = {
    default: {
      match: async () => undefined,
      put: async () => {
        puts += 1;
      },
    },
  };
  t.after(() => {
    globalThis.fetch = originalFetch;
    globalThis.caches = originalCaches;
  });

  const response = await worker.fetch(
    makeRequest("/share/id"),
    { CACHE_HOST: "public.example" },
    { waitUntil: () => {} },
  );
  assert.equal(response.headers.get("set-cookie"), "session=user-secret");
  assert.equal(puts, 0);
});

test("bypasses cache for cookie, rsc, next-action, authorization, and share query strings", async (t) => {
  const originalFetch = globalThis.fetch;
  const originalCaches = globalThis.caches;
  let puts = 0;
  let matches = 0;
  globalThis.fetch = async () => new Response("ok");
  globalThis.caches = {
    default: {
      match: async () => {
        matches += 1;
        return undefined;
      },
      put: async () => {
        puts += 1;
      },
    },
  };
  t.after(() => {
    globalThis.fetch = originalFetch;
    globalThis.caches = originalCaches;
  });

  const cases = [
    makeRequest("/share/id", "public.example", { cookie: "wo_session=abc" }),
    makeRequest("/share/id", "public.example", { rsc: "1" }),
    makeRequest("/share/id", "public.example", { "next-action": "abc" }),
    makeRequest("/share/id", "public.example", { authorization: "Bearer x" }),
    makeRequest("/share/id?cachebust=1", "public.example"),
  ];
  for (const req of cases) {
    await worker.fetch(req, { CACHE_HOST: "public.example" }, { waitUntil: () => {} });
  }
  assert.equal(matches, 0);
  assert.equal(puts, 0);
});

test("skips caching when origin sends private/no-store/vary:cookie and caps TTL", async (t) => {
  const originalFetch = globalThis.fetch;
  const originalCaches = globalThis.caches;
  const stored = [];
  globalThis.caches = {
    default: {
      match: async () => undefined,
      put: async (_req, res) => {
        stored.push(res.headers.get("cache-control"));
      },
    },
  };
  t.after(() => {
    globalThis.fetch = originalFetch;
    globalThis.caches = originalCaches;
  });

  for (const headers of [
    { "Cache-Control": "private, max-age=60" },
    { "Cache-Control": "no-store" },
    { Vary: "Cookie" },
  ]) {
    globalThis.fetch = async () => new Response("x", { headers });
    await worker.fetch(
      makeRequest("/share/id"),
      { CACHE_HOST: "public.example" },
      { waitUntil: () => {} },
    );
  }
  assert.equal(stored.length, 0);

  globalThis.fetch = async () =>
    new Response("ok", { headers: { "Cache-Control": "public, max-age=60" } });
  await worker.fetch(
    makeRequest("/share/id"),
    { CACHE_HOST: "public.example" },
    { waitUntil: () => {} },
  );
  assert.deepEqual(stored, ["public, max-age=60"]);
});

test("honors s-maxage=0 and bypasses cache for /_next/static query strings", async (t) => {
  const originalFetch = globalThis.fetch;
  const originalCaches = globalThis.caches;
  const stored = [];
  globalThis.caches = {
    default: {
      match: async () => undefined,
      put: async (req, res) => {
        stored.push([req.url, res.headers.get("cache-control")]);
      },
    },
  };
  t.after(() => {
    globalThis.fetch = originalFetch;
    globalThis.caches = originalCaches;
  });

  globalThis.fetch = async () =>
    new Response("ok", {
      headers: { "Cache-Control": "public, max-age=3600, s-maxage=0" },
    });
  await worker.fetch(
    makeRequest("/share/id"),
    { CACHE_HOST: "public.example" },
    { waitUntil: () => {} },
  );
  assert.equal(stored.length, 0);

  globalThis.fetch = async () => new Response("js");
  await worker.fetch(
    makeRequest("/_next/static/chunks/a.js?x=1"),
    { CACHE_HOST: "public.example" },
    { waitUntil: () => {} },
  );
  assert.equal(stored.length, 0);
});

test("returns cached response on hit without calling origin fetch", async (t) => {
  const originalFetch = globalThis.fetch;
  const originalCaches = globalThis.caches;
  let fetchCalls = 0;
  let matchCalls = 0;
  globalThis.fetch = async () => {
    fetchCalls += 1;
    return new Response("origin");
  };
  globalThis.caches = {
    default: {
      match: async () => {
        matchCalls += 1;
        return new Response("cached", { headers: { "X-Cache": "HIT" } });
      },
      put: async () => {
        throw new Error("should not put on cache hit");
      },
    },
  };
  t.after(() => {
    globalThis.fetch = originalFetch;
    globalThis.caches = originalCaches;
  });

  const response = await worker.fetch(
    makeRequest("/share/id"),
    { CACHE_HOST: "public.example" },
    { waitUntil: () => {} },
  );
  assert.equal(matchCalls, 1);
  assert.equal(fetchCalls, 0);
  assert.equal(response.headers.get("x-cache"), "HIT");
  assert.equal(await response.text(), "cached");
});

test("bypasses cache for non-GET requests", async (t) => {
  const originalFetch = globalThis.fetch;
  const originalCaches = globalThis.caches;
  let fetchCalls = 0;
  let matchCalls = 0;
  let putCalls = 0;
  globalThis.fetch = async (request) => {
    fetchCalls += 1;
    return new Response(request.method);
  };
  globalThis.caches = {
    default: {
      match: async () => {
        matchCalls += 1;
        return undefined;
      },
      put: async () => {
        putCalls += 1;
      },
    },
  };
  t.after(() => {
    globalThis.fetch = originalFetch;
    globalThis.caches = originalCaches;
  });

  for (const method of ["POST", "HEAD"]) {
    const req = new Request("https://public.example/share/id", { method });
    const response = await worker.fetch(
      req,
      { CACHE_HOST: "public.example" },
      { waitUntil: () => {} },
    );
    assert.equal(response.status, 200);
  }
  assert.equal(fetchCalls, 2);
  assert.equal(matchCalls, 0);
  assert.equal(putCalls, 0);
});

test("handles origin responses with immutable headers", async (t) => {
  const originalFetch = globalThis.fetch;
  const originalCaches = globalThis.caches;
  const stored = [];
  globalThis.fetch = async () => {
    const res = new Response("immutable body", {
      status: 200,
      headers: { "content-type": "text/html" },
    });
    res.headers.set = () => {
      throw new TypeError("Can't modify immutable headers.");
    };
    return res;
  };
  globalThis.caches = {
    default: {
      match: async () => undefined,
      put: async (_req, res) => {
        stored.push(res);
      },
    },
  };
  t.after(() => {
    globalThis.fetch = originalFetch;
    globalThis.caches = originalCaches;
  });

  const pending = [];
  const response = await worker.fetch(
    makeRequest("/share/immutable"),
    { CACHE_HOST: "public.example" },
    { waitUntil: (p) => pending.push(p) },
  );
  await Promise.all(pending);
  assert.equal(response.status, 200);
  assert.equal(await response.text(), "immutable body");
  assert.equal(stored.length, 1);
  assert.equal(stored[0].headers.get("cache-control"), "public, max-age=300");
});
