// Starts and stops the server under test for the smoke tests. Has no tests and no side effects on import.
import { spawn } from "node:child_process";
import { once } from "node:events";
import { existsSync } from "node:fs";
import { createServer } from "node:net";
import { setTimeout as sleep } from "node:timers/promises";
import { fileURLToPath } from "node:url";

export const EXIT_EVENTS = ["exit", "SIGINT", "SIGTERM", "SIGHUP"];

const NEXT_CLI = fileURLToPath(new URL("../node_modules/next/dist/bin/next", import.meta.url));

/** How to start the built app and recognise it. */
export const nextServer = {
  command(port) {
    const next = existsSync(NEXT_CLI) ? [process.execPath, NEXT_CLI] : ["pnpm", "exec", "next"];
    return [...next, "start", "--hostname", "127.0.0.1", "--port", `${port}`];
  },
  // Next prints this only once it listens, so another Presence OS server on the port cannot pass for this one.
  readyOutput: /Ready in/,
  verifyResponse: (response, body) =>
    /^[0-9a-f]{32}$/.test(response.headers.get("x-request-id") ?? "") &&
    /^00-[0-9a-f]{32}-[0-9a-f]{16}-01$/.test(response.headers.get("traceparent") ?? "") &&
    body.includes("Presence OS"),
};

/** fetch() that cannot hang, neither on the headers nor on the body, and does not follow redirects. */
export const boundedFetch = (url, options = {}, timeoutMs = 5000) =>
  fetch(url, { redirect: "manual", ...options, signal: AbortSignal.timeout(timeoutMs) });

/** Binds and frees a loopback port; 0 picks a free one. Rejects if something already listens there. */
async function bind(port) {
  const probe = createServer().listen(port, "127.0.0.1");
  await once(probe, "listening"); // rejects on "error"
  const bound = probe.address().port;
  probe.close();
  await once(probe, "close");
  return bound;
}

/** The requested port if it is valid and unused, or a free one when none is requested. */
export async function choosePort(requested) {
  if (requested === undefined) return bind(0);
  if (!/^[1-9]\d{0,4}$/.test(requested) || Number(requested) > 65535) {
    throw new Error(`smoke port must be an integer from 1 to 65535, got "${requested}"`);
  }
  try {
    return await bind(Number(requested));
  } catch (error) {
    if (error.code !== "EADDRINUSE") throw error;
    throw new Error(
      `smoke port ${requested} is occupied: refusing to test a stale server this run did not start`,
      { cause: error },
    );
  }
}

/** Polls until `condition()` is true (then true) or the time is up (then false). */
export async function waitFor(condition, timeoutMs) {
  const deadline = performance.now() + timeoutMs;
  while (!condition()) {
    if (performance.now() >= deadline) return false;
    await sleep(50);
  }
  return true;
}

/**
 * The detached process group of one child, killed if this process ends first. Create it before spawning, so that a
 * signal during startup is covered too. Once the group is gone its ID may be reused, so it is never signalled again.
 */
class ProcessGroup {
  pid; // set as soon as spawn() returns
  #retired = false;

  constructor() {
    // A detached group does not get the terminal's Ctrl-C, and a signal's default action skips "exit" handlers, so
    // signals are turned into a normal exit.
    const quit = () => process.exit(1);
    this.listeners = EXIT_EVENTS.map((event) => [
      event,
      event === "exit" ? () => this.signal("SIGKILL") : quit,
    ]);
    for (const [event, listener] of this.listeners) process.once(event, listener);
  }

  disarm() {
    for (const [event, listener] of this.listeners) process.off(event, listener);
  }

  /** Signals every process in the group (0 only checks). Returns false when the group has no process left. */
  signal(signal) {
    if (this.#retired || !this.pid) return false;
    try {
      return process.kill(-this.pid, signal);
    } catch (error) {
      if (error.code !== "ESRCH") throw error;
      this.#retired = true;
      return false;
    }
  }

  isAlive() {
    return this.signal(0);
  }
}

// A child that could not be spawned has no pid, and there is no child at all when spawn() itself threw.
const hasExited = (child) =>
  child?.pid === undefined || child.exitCode !== null || child.signalCode !== null;

/** Resolves once the server this run started answers correctly; rejects if it exits or runs out of time. */
async function waitUntilReady({ child, group, url, output }, options) {
  const { readyOutput, verifyResponse = () => true, timeoutMs } = options;
  const deadline = performance.now() + timeoutMs;
  const remaining = () => deadline - performance.now();
  let failure = `no response within ${timeoutMs} ms`;
  let announced = !readyOutput;
  while (remaining() > 0) {
    announced ||= readyOutput.test(output());
    let verified = false;
    if (announced) {
      const probeMs = Math.ceil(Math.min(1000, Math.max(50, remaining()))); // AbortSignal takes whole numbers only
      try {
        const response = await boundedFetch(url, {}, probeMs);
        const body = await response.text();
        verified = response.status === 200 && verifyResponse(response, body);
        failure = `no valid response within ${timeoutMs} ms (last status ${response.status}); another server may have taken the port`;
      } catch (error) {
        // fetch() reports a refused or cut connection as TypeError: not ready yet, so try again.
        if (error.name !== "TimeoutError" && !(error instanceof TypeError)) throw error;
      }
    }
    // Checked before trusting an answer: if our server is gone, something else answered.
    if (hasExited(child)) {
      throw new Error(`exited early (status ${child.exitCode}, signal ${child.signalCode})`);
    }
    if (verified && group.isAlive()) return;
    await sleep(Math.min(100, Math.max(0, remaining())));
  }
  throw new Error(failure);
}

/**
 * Starts `command(port)` in its own process group and resolves once it is ready: its output matched `readyOutput` (if
 * given), and it answered 200 with a response `verifyResponse(response, body)` accepts. Otherwise leaves nothing running.
 */
export async function startServer({
  requestedPort,
  command,
  timeoutMs = 15_000,
  spawnFn = spawn,
  ...ready
}) {
  if (process.platform === "win32") {
    throw new Error("the smoke server needs POSIX process groups; run it on Linux, macOS or WSL");
  }
  const port = await choosePort(requestedPort);
  const [file, ...args] = command(port);
  const group = new ProcessGroup();
  let output = "";
  let closed;
  const server = { group, port, url: `http://127.0.0.1:${port}/`, output: () => output };
  try {
    const child = spawnFn(file, args, { detached: true, stdio: ["ignore", "pipe", "pipe"] });
    child.once("error", () => {}); // first, so that a failure below cannot leave "error" unhandled
    server.child = child;
    group.pid = child.pid;
    closed = new Promise((resolve) => child.once("close", resolve));
    child.once("exit", () => group.isAlive()); // notes at once if the whole group is gone
    for (const stream of [child.stdout, child.stderr]) {
      // There are no streams when the process is out of file descriptors (EMFILE).
      stream?.setEncoding("utf8").on("data", (chunk) => {
        output = (output + chunk).slice(-4096);
      });
    }
    await once(child, "spawn"); // rejects when the command cannot be run
    await waitUntilReady(server, { ...ready, timeoutMs });
    return server;
  } catch (error) {
    const teardown = await stopServer(server).then(
      () => "",
      (failure) => `; ${failure.message}`,
    );
    await Promise.race([closed, sleep(500)]); // let the last output arrive
    throw new Error(`web app did not start: ${error.message}${teardown}\n${output}`, {
      cause: error,
    });
  }
}

/** startServer() for the built app. */
export const startNextServer = (options) => startServer({ ...nextServer, ...options });

/** Ends the whole process group, then checks that the port is free. Repeated calls share one result. */
export function stopServer(server) {
  server.stopped ??= endGroup(server);
  return server.stopped;
}

async function endGroup({ child, group, port }) {
  const isGone = () => hasExited(child) && !group.isAlive();
  try {
    group.signal("SIGTERM");
    if (!(await waitFor(isGone, 3000))) {
      group.signal("SIGKILL");
      if (!(await waitFor(isGone, 2000))) {
        throw new Error(`process group ${child.pid} is still running after SIGKILL`);
      }
    }
    // The group is gone, so whoever holds the port now is not ours to signal.
    await bind(port).catch((error) => {
      throw new Error(`port ${port} is occupied by another process after the server ended`, {
        cause: error,
      });
    });
  } finally {
    group.disarm();
  }
}
