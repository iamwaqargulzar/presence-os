// Starts the built app and checks the placeholder page, request-ID header and edge trace start. Run `pnpm build` first.
import assert from "node:assert/strict";
import { after, before, test } from "node:test";
import { boundedFetch, startNextServer, stopServer } from "./smoke_server.mjs";

let server;

// Uses a free port unless PRESENCE_SMOKE_PORT names one, which must then be unused.
before(async () => {
  server = await startNextServer({ requestedPort: process.env.PRESENCE_SMOKE_PORT });
});

after(() => server && stopServer(server));

/** GETs the page and always reads the whole body, so no assertion can leave a response open. */
async function get(headers = {}) {
  const res = await boundedFetch(server.url, { headers });
  return { status: res.status, headers: res.headers, body: await res.text() };
}

test("placeholder page responds with a request ID", { timeout: 10_000 }, async () => {
  const res = await get();
  assert.equal(res.status, 200);
  assert.match(res.body, /Presence OS/);
  assert.match(res.headers.get("x-request-id") ?? "", /^[0-9a-f]{32}$/);
});

test("unsafe incoming request ID is replaced", { timeout: 10_000 }, async () => {
  const res = await get({ "x-request-id": "bad id {}" });
  assert.match(res.headers.get("x-request-id") ?? "", /^[0-9a-f]{32}$/);
});

test("the public edge starts its own trace and never continues an incoming one", {
  timeout: 10_000,
}, async () => {
  const trace = "4bf92f3577b34da6a3ce929d0e0e4736";
  for (const incoming of [
    `00-${trace}-00f067aa0ba902b7-01`,
    `00-${"0".repeat(32)}-00f067aa0ba902b7-01`,
    "",
  ]) {
    const res = await get(incoming ? { traceparent: incoming } : {});
    const header = res.headers.get("traceparent") ?? "";
    assert.match(header, /^00-[0-9a-f]{32}-[0-9a-f]{16}-01$/);
    assert.notEqual(header.slice(3, 35), trace);
    assert.notEqual(header.slice(3, 35), "0".repeat(32));
  }
});
