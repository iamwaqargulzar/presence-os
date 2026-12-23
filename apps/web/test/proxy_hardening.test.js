// Checks which paths reach the edge proxy and that it never keeps a caller's request ID. Run `pnpm build` first.
import assert from "node:assert/strict";
import { once } from "node:events";
import { createServer } from "node:http";
import { after, before, test } from "node:test";
import { fileURLToPath } from "node:url";
import next from "next";
import nextConfig from "../next.config.ts";

let app;
let server;

// In this process and on a free port, so it cannot collide with the smoke test or outlive the run.
before(async () => {
  app = next({ dev: false, dir: fileURLToPath(new URL("..", import.meta.url)) });
  await app.prepare();
  server = createServer(app.getRequestHandler()).listen(0, "127.0.0.1");
  await once(server, "listening");
});

after(async () => {
  server?.closeAllConnections();
  server?.close();
  await app?.close();
});

async function get(path, headers = {}) {
  const res = await fetch(`http://127.0.0.1:${server.address().port}${path}`, { headers });
  await res.arrayBuffer();
  return res;
}

test("a valid incoming request ID is replaced", async () => {
  const send = () => get("/", { "x-request-id": "caller-chosen-123" });
  const ids = [await send(), await send()].map((res) => res.headers.get("x-request-id"));
  for (const id of ids) assert.match(id ?? "", /^[0-9a-f]{32}$/);
  assert.notEqual(ids[0], ids[1]);
});

test("only the exact static paths skip the proxy", async () => {
  for (const path of [
    "/_next/staticfoo",
    "/favicon.icoX/admin",
    "/faviconXico",
    "/_next/imagefoo",
  ]) {
    assert.match((await get(path)).headers.get("x-request-id") ?? "", /^[0-9a-f]{32}$/, path);
  }
  for (const path of ["/_next/static/a.js", "/_next/image", "/favicon.ico"]) {
    assert.equal((await get(path)).headers.get("x-request-id"), null, path);
  }
});

test("image optimization is off", async () => {
  assert.equal(nextConfig.images?.unoptimized, true);
  assert.equal((await get("/_next/image?url=%2Fa.png&w=640&q=75")).status, 404);
});
