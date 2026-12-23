// Checks that the smoke server helper never tests a stale server and never leaves a process, socket or listener behind.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { EventEmitter, once } from "node:events";
import { createServer } from "node:http";
import { test } from "node:test";
import {
  boundedFetch,
  choosePort,
  EXIT_EVENTS,
  nextServer,
  startNextServer,
  startServer,
  stopServer,
  waitFor,
} from "./smoke_server.mjs";

const LIMIT = { timeout: 10_000 };
const node = (script) => [process.execPath, "-e", script];
const idle = "setInterval(() => {}, 1000);";

/** A single-process server that runs `handler`, the source of a request listener. */
const simpleServer = (port, handler = '(_, res) => res.end("ok")') =>
  node(`require("node:http").createServer(${handler}).listen(${port}, "127.0.0.1");`);

// Like `pnpm exec` -> `next-server`: killing the parent alone leaves the grandchild listening. It answers with its PID.
const nestedServer = (port, { ignoreSigterm = false } = {}) => {
  const [, , listen] = simpleServer(port, "(_, res) => res.end(String(process.pid))");
  const grandchild = `${ignoreSigterm ? 'process.on("SIGTERM", () => {});' : ""} ${listen}`;
  return node(`
    require("node:child_process").spawn(process.execPath, ["-e", ${JSON.stringify(grandchild)}], { stdio: "inherit" });
    ${idle}`);
};

const isDead = (pid) => {
  try {
    process.kill(pid, 0);
    return false;
  } catch (error) {
    return error.code === "ESRCH";
  }
};
const assertDead = async (pid) => {
  assert.ok(Number.isInteger(pid) && pid > 0, `not a PID: ${pid}`);
  assert.ok(await waitFor(() => isDead(pid), 5000), `process ${pid} is still running`);
};
const assertPortFree = async (port) => assert.equal(await choosePort(`${port}`), port);
const listenerCounts = () => EXIT_EVENTS.map((event) => process.listenerCount(event));
const read = async (url, timeoutMs) => (await boundedFetch(url, {}, timeoutMs)).text();

/** startServer() whose server is stopped when the test ends, whatever the test did. */
async function start(t, options, starter = startServer) {
  const server = await starter(options);
  t.after(() => stopServer(server).catch(() => {})); // each test asserts its own stopServer() result
  return server;
}

/** A server this run did not launch, listening on `port` in this process. */
function occupy(t, port, handler = (_, res) => res.end("other")) {
  const other = createServer(handler).listen(port, "127.0.0.1");
  t.after(() => {
    other.close();
    other.closeAllConnections();
  });
  return other;
}

test("an occupied port is refused before anything is launched", LIMIT, async (t) => {
  const stale = occupy(t, 0);
  await once(stale, "listening");
  let launched = false;
  const command = (port) => {
    launched = true;
    return simpleServer(port);
  };
  const requestedPort = `${stale.address().port}`;
  await assert.rejects(start(t, { requestedPort, command }), /occupied.*stale/);
  assert.equal(launched, false);
});

test("an invalid port is refused", LIMIT, async () => {
  for (const port of ["", "0", "-1", "65536", "3199x", "3199.5", " 3199", "0x50", "1e3"]) {
    await assert.rejects(choosePort(port), /integer from 1 to 65535/, port);
  }
});

test("a platform without process groups is refused", LIMIT, async (t) => {
  const platform = Object.getOwnPropertyDescriptor(process, "platform");
  t.after(() => Object.defineProperty(process, "platform", platform));
  Object.defineProperty(process, "platform", { ...platform, value: "win32" });
  await assert.rejects(start(t, { command: simpleServer }), /POSIX/);
});

for (const ignoreSigterm of [false, true]) {
  const how = ignoreSigterm ? "that ignores SIGTERM" : "that outlives its parent";
  test(`teardown ends a grandchild ${how}`, LIMIT, async (t) => {
    const server = await start(t, { command: (port) => nestedServer(port, { ignoreSigterm }) });
    const grandchild = Number(await read(server.url));
    assert.notEqual(grandchild, server.child.pid);
    await stopServer(server);
    await assertDead(server.child.pid);
    await assertDead(grandchild);
    await assertPortFree(server.port);
  });
}

test("a server that exits early fails at once with its status and output", LIMIT, async (t) => {
  const started = performance.now();
  const command = () => node('console.error("no build"); process.exit(7)');
  await assert.rejects(start(t, { command }), /exited early \(status 7, signal null\)\nno build/);
  assert.ok(performance.now() - started < 5000);
});

test("a server that never answers is torn down before the error", LIMIT, async (t) => {
  const command = () => node(`console.error("pid=" + process.pid); ${idle}`);
  const error = await start(t, { command, timeoutMs: 1000 }).catch((e) => e);
  assert.match(error.message, /no response within 1000 ms/);
  await assertDead(Number(/pid=(\d+)/.exec(error.message)[1]));
});

test(
  "a server that accepts but never answers does not stretch the startup deadline",
  LIMIT,
  async (t) => {
    const started = performance.now();
    const command = (port) => simpleServer(port, "() => {}");
    await assert.rejects(start(t, { command, timeoutMs: 1200 }), /no response within 1200 ms/);
    assert.ok(performance.now() - started < 3000);
  },
);

test("another server that takes the port after the check is not accepted", LIMIT, async (t) => {
  const before = listenerCounts();
  const command = (port) => {
    occupy(t, port);
    return node(`console.error("pid=" + process.pid); ${idle}`); // stays alive and never listens
  };
  const verifyResponse = (_, body) => body === "ok";
  const error = await start(t, { command, verifyResponse, timeoutMs: 1000 }).catch((e) => e);
  assert.match(error.message, /no valid response within 1000 ms \(last status 200\)/);
  assert.match(error.message, /port \d+ is occupied by another process/);
  await assertDead(Number(/pid=(\d+)/.exec(error.message)[1]));
  assert.deepEqual(listenerCounts(), before);
});

test(
  "another Presence OS server that takes the port is not accepted as the built app",
  LIMIT,
  async (t) => {
    let impostor;
    const command = (port) => {
      impostor = occupy(t, port, (_, res) => {
        res.setHeader("x-request-id", "a".repeat(32));
        res.setHeader("traceparent", `00-${"a".repeat(32)}-${"b".repeat(16)}-01`);
        res.end("Presence OS");
      });
      return nextServer.command(port);
    };
    await assert.rejects(start(t, { command }, startNextServer), /exited early.*EADDRINUSE/s);
    assert.ok(impostor.listening);
    // Its answers alone would pass, so only the output of our own process tells the two apart.
    const response = await boundedFetch(`http://127.0.0.1:${impostor.address().port}/`);
    assert.ok(nextServer.verifyResponse(response, await response.text()));
  },
);

test(
  "a group that is gone is never signalled again, even if its port is taken",
  LIMIT,
  async (t) => {
    const before = listenerCounts();
    const server = await start(t, { command: simpleServer });
    process.kill(-server.child.pid, "SIGKILL");
    await once(server.child, "exit");
    const other = occupy(t, server.port);
    await once(other, "listening");
    const kill = t.mock.method(process, "kill", () => true); // as if the group ID were in use again
    const stopped = stopServer(server);
    assert.equal(stopServer(server), stopped);
    await assert.rejects(stopped, /port \d+ is occupied by another process/);
    assert.equal(kill.mock.callCount(), 0);
    assert.deepEqual(listenerCounts(), before);
    assert.ok(other.listening);
  },
);

test(
  "a server that hangs after it was ready cannot hang a request or teardown",
  LIMIT,
  async (t) => {
    const handler =
      '(_, res) => { if (!globalThis.answered) res.end("ok"); globalThis.answered = true; }';
    const server = await start(t, { command: (port) => simpleServer(port, handler) });
    await assert.rejects(read(server.url, 300), { name: "TimeoutError" });
    await stopServer(server);
    await assertDead(server.child.pid);
    await assertPortFree(server.port);
  },
);

test("repeated starts and stops leave no signal listener and no open port", LIMIT, async (t) => {
  const before = listenerCounts();
  const port = await choosePort();
  const requestedPort = `${port}`;
  for (let i = 0; i < 3; i++) {
    const server = await start(t, { requestedPort, command: simpleServer });
    assert.deepEqual(
      listenerCounts(),
      before.map((count) => count + 1),
    );
    await stopServer(server);
    assert.deepEqual(listenerCounts(), before);
    const failing = { "exited early": node("process.exit(1)"), ENOENT: ["/no/such/command"] };
    for (const [reason, argv] of Object.entries(failing)) {
      await assert.rejects(start(t, { requestedPort, command: () => argv }), new RegExp(reason));
      assert.deepEqual(listenerCounts(), before);
    }
    await assert.rejects(start(t, { requestedPort, command: () => [""] })); // spawn() itself throws
    assert.deepEqual(listenerCounts(), before);
    await assertPortFree(port);
  }
});

// Out of file descriptors, spawn() returns a child without PID or streams and emits "error" afterwards.
const broken = {
  setEncoding() {
    throw new Error("setup failed");
  },
};
for (const [how, streams, reason] of [
  ["without streams", {}, /did not start: spawn EMFILE/],
  ["whose setup throws", { stdout: broken }, /did not start: setup failed/],
]) {
  test(`a child ${how} that fails with EMFILE leaves no listener behind`, LIMIT, async (t) => {
    const before = listenerCounts();
    const child = Object.assign(new EventEmitter(), { exitCode: null, signalCode: null }, streams);
    let handled = false;
    const spawnFn = () => {
      process.nextTick(() => {
        const error = Object.assign(new Error("spawn EMFILE"), { code: "EMFILE" });
        handled = child.emit("error", error); // throws, which fails the test, if nothing listens
      });
      return child;
    };
    await assert.rejects(start(t, { command: simpleServer, spawnFn }), reason);
    assert.ok(handled);
    assert.deepEqual(listenerCounts(), before);
  });
}

/** Runs `startServer(options)`, then `ending`, in a process of its own. `options` and `ending` are source code. */
function runApart(t, options, ending) {
  const script = `
    import { boundedFetch, startServer } from ${JSON.stringify(import.meta.resolve("./smoke_server.mjs"))};
    const { url } = await startServer(${options});
    const pid = await (await boundedFetch(url)).text();
    process.stdout.write(pid, () => ${ending});`;
  const run = spawn(process.execPath, ["--input-type=module", "-e", script], {
    stdio: ["ignore", "pipe", "inherit"],
  });
  t.after(() => run.kill()); // SIGTERM, so that it takes its own server with it
  return run;
}

for (const ending of ["process.exit(1)", 'process.kill(process.pid, "SIGINT")']) {
  test(`a run that ends with ${ending} leaves nothing behind`, LIMIT, async (t) => {
    const port = await choosePort();
    const command = `() => ${JSON.stringify(nestedServer(port))}`;
    const run = runApart(t, `{ requestedPort: "${port}", command: ${command} }`, ending);
    let output = "";
    run.stdout.on("data", (chunk) => {
      output += chunk;
    });
    await once(run, "close");
    assert.match(output, /^\d+$/);
    await assertDead(Number(output));
    await assertPortFree(port);
  });
}

for (const signal of ["SIGINT", "SIGTERM", "SIGHUP"]) {
  test(`a run that gets ${signal} during startup leaves nothing behind`, LIMIT, async (t) => {
    const port = await choosePort();
    const command = `() => ${JSON.stringify(nestedServer(port))}`;
    // The server answers but is never accepted, so the run is still inside startServer().
    const options = `{ requestedPort: "${port}", command: ${command}, verifyResponse: () => false }`;
    const run = runApart(t, options, "0");
    let grandchild;
    while (!grandchild) {
      t.signal.throwIfAborted();
      grandchild = Number(await read(`http://127.0.0.1:${port}/`, 500).catch(() => 0));
    }
    run.kill(signal);
    assert.deepEqual(await once(run, "close"), [1, null]);
    await assertDead(grandchild);
    await assertPortFree(port);
  });
}

test("the built app stops completely", LIMIT, async (t) => {
  const server = await start(t, {}, startNextServer);
  assert.match(await read(server.url), /Presence OS/);
  await stopServer(server);
  await assertDead(server.child.pid);
  await assert.rejects(boundedFetch(server.url));
  await assertPortFree(server.port);
});
