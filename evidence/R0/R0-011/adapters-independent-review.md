# R0-011 — Independent process-control and security review

**Verdict: `REQUEST_CHANGES`**

**10 BLOCKER · 6 MAJOR · 1 MINOR · 1 NIT**

The adapter does not yet satisfy the R0-011 process-control acceptance criteria. Several failures allow a worker to outlive cancellation, prevent the controller from enforcing deadlines, invalidate usage accounting, or advance a failed worker to verification.

I recommend withholding approval for live autonomous development runs until the blockers are repaired and independently re-reviewed.

This report is formatted for `evidence/R0/R0-011/adapters-independent-review.md`. The workspace is read-only, so I could not save it there.

---

## 1. Review record

| Field | Value |
|---|---|
| Task | R0-011 |
| Review date | 2026-12-23 |
| Reviewer | OpenAI Codex, GPT-6 |
| Review type | Independent adversarial source review and bounded regression probes |
| Branch | `feat/R0-012-dev-sandbox-supply-chain` |
| Reviewed commit | `fc09f16f61e8ebe2001fb508bd2bbc42cead3edb` |
| Local checkout | `fix/R0-011-e028-e029-lane-serialization` |
| Python used for probes | 3.15.2 |
| Code changes | None |
| Migration changes | None |
| External worker/model calls | None |
| Review token/cost telemetry | Unavailable |

All line numbers below refer to the reviewed commit, obtained directly through `git show`. The local checkout was not used as the implementation baseline.

### Scope

The following files were inspected together.

| Reference | File |
|---|---|
| A | `apps/core/presence_core/devctl/adapters.py` |
| C | `apps/core/presence_core/devctl/controller.py` |
| K | `apps/core/presence_core/devctl/contracts.py` |
| T | `apps/core/presence_core/devctl/tests.py` |
| F | `apps/core/presence_core/devctl/fake_harness.py` |
| S | `infra/devsandbox/run-sandbox` |
| O | `apps/core/presence_core/observability.py` |

Additional inspection covered the sandbox implementation, registry, settings, database migration, management command, Git operations, proxy, relevant ADRs, and R0-011/R0-012 specifications.

### Threat model

The review assumes that worker output, worker-created files, protocol messages, and descendant processes may be faulty or hostile. Controller-owned configuration is normally trusted, with malformed configuration and corrupted persisted state considered separately.

The Docker/gVisor boundary and host installation were inspected through their source. They were not exercised on the Worker VM.

**Evidence classifications**

- **Reproduced** means the observed behavior was confirmed using the pinned Python implementation with bounded inputs, isolated subprocesses, or mocked dependencies.
- **Source-confirmed** means the failure follows directly from the implementation. Its full operating-system or deployment scenario was not executed.
- **Conditional** identifies a finding requiring an additional configuration, platform, or protocol assumption.

---

## 2. Executive findings

| ID | Severity | Finding |
|---|---|---|
| B01 | BLOCKER | Cancellation reports success despite failed teardown |
| B02 | BLOCKER | Launch and recovery lack exclusive, durable ownership |
| B03 | BLOCKER | Stale process-group identifiers can target unrelated processes |
| B04 | BLOCKER | Blocking pipe operations defeat controller deadlines |
| B05 | BLOCKER | Unbounded stdout, queues, and drain batches exhaust controller resources |
| B06 | BLOCKER | Reader exceptions and launch failures bypass reliable cleanup |
| B07 | BLOCKER | Terminal failure and limit events can be overwritten by success |
| B08 | BLOCKER | Invalid usage values defeat accounting or crash enforcement |
| B09 | BLOCKER | Worker-controlled data bypasses redaction boundaries |
| B10 | BLOCKER | Subscription credential isolation remains insufficient |
| M01 | MAJOR | Handshake assigns work prematurely and accepts incomplete evidence |
| M02 | MAJOR | Credential routing fails open on malformed inputs |
| M03 | MAJOR | Message deduplication and child accounting are unsound |
| M04 | MAJOR | Malformed protocol objects raise uncaught exceptions |
| M05 | MAJOR | Controller lifetime and recovery undermine cumulative hard limits |
| M06 | MAJOR | Resume verification misses persistent worker-controlled state |
| m01 | MINOR | Process scanning mishandles non-UTF-8 process names |
| n01 | NIT | Process-control documentation overstates established guarantees |

---

# 3. BLOCKER findings

## B01 — Cancellation reports success despite failed teardown

**Severity:** `BLOCKER`  
**Location:** C:753–796, 927–960, 965–985; K:59–62  
**Evidence:** Reproduced

`cancel_run()` discards the return values of both `_stop_sandbox()` and `stop_tree()` or `kill_run_processes()`.

It subsequently:

1. Records `CANCELLED`.
2. Clears `process_group_id`.
3. Releases the lease.
4. Attempts to remove the worktrees.

I reproduced this using a mocked sandbox stop and adapter stop that both returned `False`. The controller still requested the `CANCELLED` transition and invoked cleanup.

The same weakness exists in `_finish_worker()`. Failed teardown changes `VERIFYING` to `ORPHANED`, but leaves other intended terminal outcomes unchanged.

A timed-out or failed worker can therefore remain active after the controller has discarded its recovery metadata.

`recover_orphaned_run()` also clears the PGID when teardown fails. An explicit `requeue()` can subsequently return the run to `READY` without establishing that the previous worker is gone.

### Minimal fix

- Centralize teardown in a single controller operation returning a structured result for container, launcher, descendants, and reader termination.
- Require verified termination before recording `CANCELLED`, `TIMED_OUT`, `WORKER_FAILED`, or `BUDGET_EXHAUSTED`.
- Preserve the process identity, workspace, and exclusive ownership while termination remains uncertain.
- Reject requeue until cleanup succeeds.
- Extend the state machine and database trigger where necessary to represent pending or failed cleanup safely.

### Required regression

Force both teardown operations to fail during cancellation, timeout, handshake failure, and budget exhaustion. Assert that no successful terminal cleanup, workspace removal, or replacement launch occurs.

---

## B02 — Launch and recovery lack exclusive, durable ownership

**Severity:** `BLOCKER`  
**Location:** C:412–435, 456–469, 514–530, 570–615, 685–692, 927–946; A:253–293  
**Evidence:** Source-confirmed

The per-task database lease does not provide exclusive ownership of the launch operation.

`launch_worker()` receives a `WORKSPACE_READY` run and starts its worker without first verifying that the current controller owns the live lease or atomically claiming the launch.

Two controllers can observe the same state and enter launch concurrently.

The subsequent `_move()` compare-and-set occurs **after** spawning. Losing that compare-and-set raises `StaleRun` without guaranteed teardown of the newly started process.

The production container's deterministic name mitigates simultaneous creation of two same-role containers. It does not resolve conflicting launch and stop operations associated with the same run ID.

There are additional failure windows:

- The controller dies after spawning but before saving the session ID and PGID.
- Approval expires during sandbox verification, which can take up to 300 seconds.
- A cancellation request increments the run version during handshake.
- An old controller continues monitoring after its lease has expired or been replaced.

`_renew()` ignores its update count, so loss of ownership is not detected.

### Minimal fix

1. Atomically claim a launch attempt under the active lease and run version.
2. Generate and persist the session ID and attempt identity before spawning.
3. Revalidate approval, cancellation, lease ownership, and version immediately before launch.
4. Require lease renewal to update exactly one eligible lease.
5. Enclose every post-spawn operation in cleanup protection, including the final state transition.
6. Associate container ownership and teardown with the specific launch attempt.

A failed ownership check must prevent further worker instructions and state advancement.

### Required regression

Use two controllers synchronized immediately before launch. Exercise cancellation and lease expiry during handshake, and controller death between `Popen()` and `_move()`.

Exactly one authorized launch may survive.

---

## B03 — Stale process-group identifiers can target unrelated processes

**Severity:** `BLOCKER`  
**Location:** A:193–202, 317–386; C:927–959, 1058–1068  
**Evidence:** Reproduced with mocked signals and process discovery

`kill_run_processes()` sends signals to `pgid` even when `_run_pids()` returns no matching process.

The persisted process identity consists of a numeric process-group ID and hostname. It contains no process start identity, boot identity, or equivalent stable handle.

A stale PGID can be reused by an unrelated process group. Recovery then risks signalling that unrelated group.

I confirmed that an empty process match still results in:

```python
os.killpg(pgid, signal.SIGTERM)
```

The individual `os.kill(target, sig)` calls also operate on numeric PIDs obtained earlier during a `/proc` scan. That introduces a separate reuse race.

Linux documents this exact race and provides PID file descriptors as stable process references. [Linux pidfd_send_signal documentation](https://man7.org/linux/man-pages/man2/pidfd_send_signal.2.html)

### Additional isolation limitation

`start_new_session=True` correctly creates a separate session and process group for the immediate child.

It cannot guarantee control over every descendant. The fallback environment marker is an inherited attribute that may disappear when a descendant executes another program with a different environment.

The sandbox container is therefore the authoritative containment boundary for production workers.

### Minimal fix

- Reject nonpositive, reserved, malformed, and controller-owned process-group identifiers.
- Retain a stable process handle for the immediate child where supported.
- Record sufficient launch identity for restart recovery, including host boot identity and process start time.
- Never signal a recovered numeric PGID without validating that it still belongs to the intended launch.
- Use verified container or per-run cgroup membership as the authoritative production cleanup mechanism.
- Treat ambiguous ownership as incomplete cleanup.

### Required regression

Simulate stale PGIDs, PID reuse between discovery and signalling, inaccessible process metadata, and a missing group leader. Assert that unrelated processes are never signalled.

---

## B04 — Blocking pipe operations defeat controller deadlines

**Severity:** `BLOCKER`  
**Location:** A:153–177, 230–235, 253–280; C:685–707  
**Evidence:** Reproduced

There are two independent blocking paths.

### A. EOF causes an unlimited process wait

At A:174:

```python
run.status, run.reason = WorkerStatus.FAILED, f"exit:{run.proc.wait()}"
```

Closing stdout does not establish process termination.

A worker can close stdout and remain alive. The controller then waits indefinitely inside `stream_events()` and cannot check cancellation, renew the lease, or enforce wall time.

I confirmed this with a local child that closed stdout and remained alive for approximately 300 ms.

| Requested wait | Observed duration |
|---|---:|
| `stream_events(wait=0)` | 303 ms |

An indefinitely running child would create an indefinitely blocked controller.

`EXIT_GRACE_SECONDS` does not protect this branch. It applies only when the queue is empty.

### B. Worker input can block before handshake timeout begins

`_launch()` writes the entire opening message synchronously before creating the handshake deadline.

A worker that does not consume stdin can block the controller when the prompt exceeds pipe capacity.

`send()` and `abort_current()` have the same issue.

Python's subprocess documentation specifically warns about blocking pipe interactions and unbounded waits. [Python subprocess documentation](https://docs.python.org/3/library/subprocess.html)

### Minimal fix

- Replace the unlimited `wait()` with `poll()` and bounded termination handling.
- Treat unexpected EOF from a still-running worker as a protocol failure.
- Establish the startup deadline before spawning or writing.
- Use bounded, cancellable writes with a finite deadline.
- Close worker stdin during teardown.
- Ensure abort and cancellation can proceed even when input delivery is blocked.

### Required regression

Exercise stdout closure with a live process, blocked stdin, an opening message larger than pipe capacity, and retained descendant stdout.

Every case must terminate within the configured deadline and cleanup grace.

---

## B05 — Unbounded stdout, queues, and drain batches exhaust controller resources

**Severity:** `BLOCKER`  
**Location:** A:84, 153–177, 271–283, 295–314, 514–534, 614–642; C:693–696, 758, 1130–1140  
**Evidence:** Reproduced with bounded inputs and source-confirmed scaling

The controller has no effective resource bounds across the event ingestion pipeline.

| Resource | Current behavior |
|---|---|
| Individual stdout line | Unlimited |
| Parsed JSON object | Unlimited structural complexity |
| Pending message queue | Unlimited |
| Events drained per monitoring iteration | Unlimited |
| Raw event artifact | Unlimited |
| Distinct actor records | Unlimited until a later budget check |
| Event persistence batch | Unlimited |

`for line in stdout` can accumulate a very large line before JSON parsing or redaction starts.

A single 500 MB line may require multiple simultaneous allocations during decoding, parsing, redaction, and serialization. These allocations occur in the controller process, outside the worker container's memory limit.

The queue is unbounded because its default factory is `queue.Queue`.

I confirmed that 4,096 queued messages were all processed in one `stream_events(wait=0)` call.

The deadline determines how long `get()` waits for an empty queue. It does not terminate consumption while messages remain available.

The handshake loop has the same deadline weakness. A continuous stream of non-handshake objects can keep the loop consuming messages beyond `HANDSHAKE_SECONDS`.

### Minimal fix

Introduce explicit resource limits at each boundary. Conservative initial values could be:

| Control | Suggested initial value |
|---|---:|
| Maximum encoded event line | 1 MiB |
| Maximum pending queue | 128 messages |
| Maximum aggregate queued bytes | 8 MiB |
| Maximum events per monitoring batch | 128 |
| Maximum JSON nesting | 64 |
| Maximum raw event artifact | 64 MiB per run |

These are proposed review defaults requiring compatibility testing against real harness output.

Read stdout as bytes using a bounded line operation. Reject oversize, excessive nesting, and aggregate-budget violations through a terminal protocol error.

Check monotonic deadlines independently of queue availability. Enforce actor and event cardinality before allocating additional records.

Queue saturation must provide bounded backpressure or controlled termination. A blocked reader must remain stoppable.

### Required regression

Test oversized terminated and unterminated lines, an event flood, excessive JSON nesting, many unique actor IDs, and continuous pre-handshake messages.

Measure controller memory and cancellation latency.

---

## B06 — Reader exceptions and launch failures bypass reliable cleanup

**Severity:** `BLOCKER`  
**Location:** A:193–202, 230–235, 249–314; C:592–615, 685–707  
**Evidence:** Reproduced

The `try` surrounding `Popen()` closes the raw artifact on spawn failure. Protection ends immediately after successful process creation.

Subsequent failures can escape without teardown.

I reproduced the following outcomes.

| Failure | Observed behavior |
|---|---|
| Invalid UTF-8 stdout | `UnicodeDecodeError`, queue remained empty |
| Raw artifact flush failure | `OSError`, queue remained empty |
| Deeply nested JSON during redaction | `RecursionError`, queue remained empty |
| Raw handle cleared during redaction | `AttributeError`, queue remained empty |
| Broken opening pipe | `BrokenPipeError`, zero `stop_tree()` calls, raw handle remained open |

The reader enqueues `None` only after normal iteration finishes.

With a dead reader and a live worker, the controller can remain in `RUNNING` until another limit intervenes. The worker may also block on its undrained stdout.

### Raw descriptor race

A:306–310 repeatedly accesses the mutable `run.raw` field.

`stop_tree()` can close the handle and set that field to `None` between the initial check and the subsequent write. Catching `ValueError` does not cover `AttributeError` or `OSError`.

Neither the reader thread nor the stdin/stdout descriptors have a complete, explicit ownership lifecycle.

The controller catches only `HandshakeError` during launch. Transport, decoding, path resolution, and other initialization failures escape that handling.

### Minimal fix

- Give the reader exclusive ownership of the raw handle.
- Store the reader thread in `_Run`.
- Use a `finally` block to publish a reliable completion or failure indication.
- Distinguish normal EOF from reader failure.
- Ensure delivery of a terminal indication cannot block forever on a full queue.
- Enclose all post-spawn initialization in cleanup protection.
- Translate expected transport and protocol failures into controlled adapter failures.
- Stop the container, terminate/reap the launcher, close pipes, and join the reader within bounded deadlines.
- Make teardown idempotent.

A redaction or artifact-writing failure must prevent successful verification.

### Required regression

Inject each failure above, including reader-start failure, and assert that worker processes, container, pipes, raw descriptor, and reader thread are all accounted for.

---

## B07 — Terminal failure and limit events can be overwritten by success

**Severity:** `BLOCKER`  
**Location:** A:475–515, 537–540, 614–652; C:693–707, 753–761  
**Evidence:** Reproduced

The normalizers mutate worker status without enforcing legal status transitions.

A subsequent success message can overwrite a previously recorded failure or limit.

Confirmed outcomes:

| Protocol sequence | Final adapter state | Controller decision |
|---|---|---|
| Claude rejected rate limit → successful result | `FINISHED` | Eligible for `VERIFYING` |
| Prime `limit` → `agent_end` | `FINISHED` | `VERIFYING` |
| Prime `error` → `agent_end` | `FINISHED` | `VERIFYING` |
| Prime child-scoped `agent_end` | `FINISHED` | Eligible for `VERIFYING` |

Prime's `agent_end` branch does not distinguish root completion from child completion.

A second race exists in `_finish_worker()`. It drains additional messages after assigning the intended next state, but only rechecks numerical limits. It does not re-evaluate terminal worker status.

A late error or provider-limit notification can therefore be persisted while the run advances to verification.

Claude's `error_max_budget_usd` result also becomes `FAILED` when the reported cost equals the configured budget. I reproduced that behavior. The documented SDK result type includes this explicit budget termination subtype. [Claude Agent SDK result types](https://code.claude.com/docs/en/agent-sdk/typescript)

### Minimal fix

- Implement an explicit worker protocol state machine.
- Make limit and failure outcomes sticky.
- Accept completion only from the root worker.
- Reject contradictory terminal sequences.
- Drain the reader to bounded completion before making the final lifecycle decision.
- Re-evaluate both worker status and usage after the final drain.
- Map the documented budget and provider-limit subtypes explicitly.

### Required regression

Exercise every failure/limit/success ordering, child completion, duplicate terminal messages, and a late limit arriving during teardown.

No failure or exhausted run may enter `VERIFYING`.

---

## B08 — Invalid usage values defeat accounting or crash enforcement

**Severity:** `BLOCKER`  
**Location:** A:44–75, 389–393, 504–507, 524–530, 622–628, 638–642; C:709–751  
**Evidence:** Reproduced

### Token values

`_add_usage()` accepts any `isinstance(value, int)`.

This includes:

- Negative integers.
- Boolean values.
- Excessively large integers outside a practical accounting range.

Missing values are ignored, while `ActorUsage` initializes counters to zero and reports them with grade B.

This violates the requirement to preserve unavailable measurements as unavailable.

### Cost values

Python's standard JSON decoder accepts non-finite number constants by default. [Python JSON documentation](https://docs.python.org/3/library/json.html)

The implementation passes numeric results into `Decimal` without validating finiteness, sign, or type sufficiently.

I reproduced the following outcomes against `_over_limit()` using the default USD limit.

| Input | Observed outcome |
|---|---|
| `NaN` | `decimal.InvalidOperation` |
| `Infinity` | USD limit detected |
| `-Infinity` | No USD limit detected |
| `1e400` | Converted to positive infinity |
| `true` | `decimal.InvalidOperation` |
| `-3` | Negative cost accepted |
| `"5"` | Cost silently unavailable |

Positive infinity does trigger the existing greater-than comparison. Negative infinity and negative values are the direct undercount cases.

A malformed cost can also contaminate persisted usage and subsequent resume calculations.

### Child depth

Prime accepts:

```python
depth = int(msg.get("depth", 1))
```

Confirmed behavior includes negative depths, Boolean conversion, arbitrary numeric strings, and uncaught `ValueError`.

A repeated `child_start` can overwrite an earlier excessive depth before the controller checks the limit.

### Minimal fix

Validate values before mutating run usage.

For integral measurements:

```python
if type(value) is not int or not 0 <= value <= MAX_COUNTER:
    raise ProtocolError("invalid_counter")
```

For monetary measurements:

```python
if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
    raise ProtocolError("invalid_cost")

amount = Decimal(str(value))
if not amount.is_finite() or amount < 0:
    raise ProtocolError("invalid_cost")
```

Additionally:

- Reject non-standard JSON number constants.
- Validate exponent and magnitude limits.
- Check the resulting accumulated totals.
- Preserve missing measurements using `UNAVAILABLE`.
- Reject invalid child depths and duplicate child creation.
- Validate configured limits and stored prior usage independently.
- Refuse successful completion where required budget evidence is missing.

A worker's self-reported usage cannot independently guarantee a hard spend limit. Enforce financial boundaries through trusted provider or proxy controls as well.

### Required regression

Cover negative values, Booleans, missing values, strings, oversized integers, non-finite numbers, duplicate depth updates, and malformed persisted usage.

---

## B09 — Worker-controlled data bypasses redaction boundaries

**Severity:** `BLOCKER`  
**Location:** A:284–290, 306–314, 472, 485, 500–514, 534, 543–545, 616–648; C:461–467, 597–604, 765–784, 1032, 1130–1140; O:49–93  
**Evidence:** Reproduced

Raw message redaction and normalized event redaction exist, but several persistence paths remain uncontrolled.

### Confirmed raw artifact leakage

`redact()` examines mapping keys to decide whether to replace their values. It does not sanitize arbitrary key text itself.

Using a synthetic bearer-like canary, I confirmed that the canary was removed from an ordinary value while remaining visible when used as a JSON object key in the raw artifact.

### Confirmed actor leakage

Claude actor names originate from `parent_tool_use_id`. Prime actor names originate from worker-controlled child fields.

The controller redacts `Event.data`, but persists `actor` directly.

A synthetic credential-like actor identifier survived normalization and would reach `DevelopmentEvent.actor` and `UsageRecord.actor_ref`.

### Additional uncontrolled paths

- Handshake mismatch values appear in exception messages.
- Prime error and limit reasons reach `state_reason`.
- Claude terminal reasons and rate-limit types reach run state.
- `state_reason` is included in provenance and reports.
- Tool names and retry fields remain unredacted in the in-memory `Event.data` object until controller persistence.

The actor columns are limited to 200 characters. Oversized identifiers introduce another failure path during database insertion.

### Minimal fix

- Validate opaque worker identifiers against a short, protocol-specific grammar.
- Assign controller-generated internal actor references.
- Persist stable error and limit codes instead of arbitrary worker explanations.
- Build normalized event data through an allowlist of known typed fields.
- Sanitize raw mapping keys, or discard unknown keys before writing.
- Redact every remaining free-text field before persistence.
- Reject invalid Unicode and enforce database-compatible lengths.
- Record redaction counts and fail closed on redaction errors.

Avoid retaining arbitrary worker output solely because its values passed a regular-expression scanner.

### Required regression

Place synthetic credential canaries in keys, nested values, actor identifiers, tool names, handshake mismatches, worker errors, and limit reasons.

Inspect the raw event file, database events, usage records, run report, audit payload, and provenance.

---

## B10 — Subscription credential isolation remains insufficient

**Severity:** `BLOCKER`  
**Location:** A:412–445; S:315–360; `docs/adrs/ADR-0043-harness-login-isolation-and-residual-risk.md`:16–24  
**Evidence:** Source-confirmed; acknowledged in proposed ADR-0043

The controller generates Claude settings that deny the harness's built-in file tools access to the login path.

The launcher mounts the subscription login read-only into the worker environment.

However, the harness and its tool subprocesses share the same worker identity. A read-only mount protects against modification while still allowing reads by that identity.

The repository already records this limitation in proposed ADR-0043.

There is an additional tool-policy problem. A:430–431 passes `--allowedTools`, which Claude's current CLI documentation describes as controlling automatic permission grants. The documented option for restricting available tools is `--tools`. [Claude Code CLI reference](https://code.claude.com/docs/en/cli-reference)

The Prime adapter does not consume `spec.allowed_tools` at all.

R0-012 revision 3, lines 7–13, explicitly requires preventing a worker task from reading the harness login through its allowed tools and paths. The proposed ADR has not superseded that acceptance criterion.

### Minimal fix

Until that boundary is demonstrated:

- Disable subscription execution profiles capable of arbitrary shell or uncontrolled tool execution.
- Enforce a tested, restrictive tool policy for each supported harness.
- Fail closed when requested tool restrictions cannot be expressed.
- Prohibit unsupported harness and credential-class combinations.
- Keep unattended execution API-only.
- Resolve ADR-0043 explicitly before accepting the documented residual risk.

### Required regression

Use a synthetic login fixture in the actual sandbox. Verify denial through every enabled tool category, subprocess route, and artifact path.

Do not use the operator's real credentials for the test.

---

# 4. MAJOR findings

## M01 — Handshake assigns work prematurely and accepts incomplete evidence

**Severity:** `MAJOR`  
**Location:** A:269–293, 457–473, 601–612; K:163–175; F:50–77  
**Evidence:** Reproduced and source-confirmed

The adapter sends `spec.task_contract` before completing handshake validation.

An incompatible worker receives the task before the controller establishes that it matches the pinned profile.

The existing fake harness emits its handshake before reading stdin, so it does not establish that sending the task early is necessary.

Additional problems:

- Prime accepts missing `children`, `None`, `False`, empty strings, and empty mappings as evidence of no stale children.
- Missing Prime thinking information can normalize to an empty reasoning configuration.
- Claude accepts every `apiKeySource` other than `"none"` for an API profile, including missing and incorrectly typed values.
- Both adapters resolve worker-reported paths using the controller's filesystem namespace.
- Embedded NUL characters in a reported path raise `ValueError`.
- A matching path, model, version, or session field is only a worker assertion. It does not independently establish the worker's identity.

I confirmed that malformed child fields passed the stale-child check and malformed API-source fields passed the API credential check.

Claude's current documentation also identifies `"none"` as absence of an API key, with multiple possible alternative authentication methods. It does not uniquely establish a subscription login. [Claude SDK ApiKeySource reference](https://code.claude.com/docs/en/agent-sdk/typescript)

### Minimal fix

- Perform a protocol-supported initialization exchange before task delivery.
- Require every mandatory field with its exact type.
- Require Prime `children` to be explicitly `[]`.
- Validate reasoning and credential source against the qualified protocol profile.
- Compare container paths directly against canonical container paths.
- Establish executable, sandbox, and credential identity through trusted launcher configuration.
- Reject unavailable mandatory capabilities during qualification.

Real Claude and Prime startup behavior needs verification before changing message ordering.

---

## M02 — Credential routing fails open on malformed inputs

**Severity:** `MAJOR`  
**Location:** A:241–247, 468–473, 578–590; C:484–489, 547–568, 635–637; S:578–603; `settings.py`:119–134  
**Evidence:** Reproduced; configuration-dependent

The controller and launcher infer sensitive behavior from command text.

```python
if "--" in cmd and any(
    Path(part).name == "run-sandbox" for part in cmd
) and "worker" in cmd:
```

This test can miss a renamed launcher or wrapper, match incidental arguments, or insert the credential option before an earlier separator belonging to a wrapper.

I confirmed that the shipped command constructs the intended API invocation. Alternative command shapes misplace or omit the credential option.

The launcher currently defaults to subscription mode when the option is missing.

A further inconsistency exists with invalid credential classes:

- `_approval()` permits any class other than `OPERATOR_SUBSCRIPTION` without approval.
- `_launch()` and `verify_sandbox()` map any class other than `API` to subscription mode.

The execution-profile table has a credential-class constraint. The persisted `run.pins` JSON is independently mutable by the runtime role under migration `0005_devctl.py`:249–252. This makes explicit validation at launch important.

### CLI argument injection assessment

Claude generally uses `--flag=value` and `Popen()` with an argument list. I found no direct shell-string injection in this path.

Prime passes model, effort, and session identifiers as separate argument elements. Leading-dash values can have parser-dependent option semantics. The controller does not validate them at this boundary.

Claude's comma-joined tool list also needs validation against the intended permission grammar.

### Minimal fix

- Construct sandbox invocations using an explicit typed launcher configuration.
- Require `--credential-class` in launcher worker and verification modes.
- Convert persisted credential classes through `CredentialClass(...)` and reject unknown values.
- Use a single exhaustive credential-mode mapping.
- Validate canonical UUID session identifiers, model IDs, supported reasoning values, and approved tool entries.
- Require exact agreement between profile, launcher, verification evidence, and runtime mode.

---

## M03 — Message deduplication and child accounting are unsound

**Severity:** `MAJOR`  
**Location:** A:89, 517–545, 614–642; C:740–750  
**Evidence:** Reproduced

Claude stores one `last_message_id` for the entire run.

Consequences include:

- Adjacent messages from different actors with identical IDs suppress usage.
- Missing IDs suppress model-call and token accounting.
- Interleaved repeated IDs can count an earlier message again.
- Later usage associated with another content block can be discarded.
- Tool calls are counted independently of message deduplication.

I confirmed both cross-actor suppression and repeated-message overcounting.

Prime creates actor records before checking the event type and permits child activity without a valid creation event. Such actors receive depth zero.

Claude hardcodes all child depths to one. Its comment claims Claude subagents cannot create further subagents. Current Claude documentation describes nested subagent support, so this assumption requires pinned-version verification. [Claude Code subagent depth documentation](https://code.claude.com/docs/en/sub-agents)

### Minimal fix

- Track message identity per actor with bounded storage.
- Define whether usage reports are snapshots or increments for each protocol.
- Reject missing or malformed mandatory message IDs.
- Deduplicate tool calls using validated tool-call identifiers.
- Maintain explicit child lifecycle and parent relationships.
- Derive child depth from validated ancestry where available.
- Disable unobservable nesting through qualified harness controls.
- Enforce child creation limits before allocating additional actor records.

---

## M04 — Malformed protocol objects raise uncaught exceptions

**Severity:** `MAJOR`  
**Location:** A:295–305, 489–507, 524–534, 548–550, 614–642; C:693–707  
**Evidence:** Reproduced

The reader validates that the top-level JSON object is a dictionary. Nested structures remain largely unchecked.

Confirmed exceptions:

| Input condition | Exception |
|---|---|
| Claude `rate_limit_info` is a nonempty list | `AttributeError` |
| Claude `message` is a string | `AttributeError` |
| Prime `type` is a list | `TypeError` |
| Prime `depth` is nonnumeric | `ValueError` |
| Deeply nested raw object | `RecursionError` |

Other unsafe inputs include malformed usage objects, non-string identifiers, unknown boolean representations, and unbounded nested fields.

Invalid JSON lines and non-object JSON values are silently discarded. This can lose accounting or terminal information while allowing a subsequent success message.

### Minimal fix

Introduce small, explicit protocol validators for recognized event types.

Require exact primitive and collection types, bounded lengths, valid identifiers, valid measurements, and supported event structures before mutation.

Convert malformed supported-protocol messages into a terminal `ProtocolError`.

Permit only explicitly classified, bounded, non-semantic extensions to be ignored.

Ensure the controller translates protocol exceptions into verified teardown and a stable failure reason.

---

## M05 — Controller lifetime and recovery undermine cumulative hard limits

**Severity:** `MAJOR`  
**Location:** C:437–454, 609–615, 709–751, 762–777, 927–946; `management/commands/devctl.py`:87–94; A:425  
**Evidence:** Source-confirmed

Several timing and accounting gaps interact.

### Controller lifetime

The default `run_until_settled()` timeout is 600 seconds. The sandbox profile permits 7,200 seconds of worker time.

A normal run can therefore outlive its driver. The method returns the current state without guaranteed teardown or transfer of supervision.

The `tick` command also creates a controller, steps live runs once, and exits.

### Lost usage during controller failure

Cumulative totals include persisted usage records, but worker consumption is normally recorded only in `_finish_worker()`.

A controller killed before that step loses the in-memory usage measurements for the attempt.

Recovery then resumes with incomplete historical totals.

### Per-attempt budget reset

Claude receives the entire `spec.limits.usd` on each launch.

Current Claude documentation states that previous-session totals do not contribute to the newly supplied budget when resuming. The CLI uses estimated spend and may exceed the requested cap. [Claude Code budget flag documentation](https://code.claude.com/docs/en/cli-reference)

The API proxy independently enforces a request count at `proxy.py`:361–379. This does not establish an exact per-run monetary or token ceiling.

### Additional discrepancies

- `_over_limit()` uses strict `>` throughout. Exact attainment does not trigger termination, despite the specifications describing hitting a limit as terminal.
- The wall clock begins after handshake.
- Controller recovery does not reconstruct lost consumption from durable, validated events.
- The global two-root-worker limit from ADR-0033 is not enforced by the per-task lease.

### Minimal fix

- Keep an active supervisor for the authorized worker lifetime or perform verified teardown before driver exit.
- Persist usage checkpoints incrementally with deduplication.
- Account for startup time.
- Calculate remaining run budget before every launch.
- Refuse resumption when the remaining budget is exhausted or cannot be established.
- Define and test inclusive budget boundaries.
- Enforce global root-worker capacity transactionally.

---

## M06 — Resume verification misses persistent worker-controlled state

**Severity:** `MAJOR`  
**Location:** C:575–585, 627–632, 992–998; S:320–353, 389–405; `git.py`:96–114  
**Evidence:** Source-confirmed

The actual worker receives a persistent writable `claude-state` directory mounted at its Claude configuration location.

The verification container receives a fresh temporary Claude directory.

The controller-side credential sweep checks the workspace and session directory, excluding `claude-state`.

Consequently, the verified filesystem differs from the filesystem used by the resumed worker.

The protected-path check also relies on `git add --all` followed by a staged diff. Ignored, untracked files can be absent from this comparison. The reviewed `.gitignore`:24 explicitly ignores `.claude/settings.local.json`.

The existing `--setting-sources=` and controller-generated settings provide meaningful mitigation for Claude settings. They do not establish that every persistent harness artifact is safe.

### Minimal fix

- Verify the actual persistent state that will be mounted.
- Separate resumable session data from harness configuration and executable extensions.
- Allowlist the persistent files required for resume.
- Check protected control paths directly on disk, including ignored files.
- Quarantine unknown configuration, plugins, executable state, and credential-bearing files.
- Ensure rerouting to another credential class cannot inherit prohibited prior state.

---

# 5. MINOR and NIT findings

## m01 — Process scanning mishandles non-UTF-8 process names

**Severity:** `MINOR`  
**Location:** A:349–386  
**Evidence:** Reproduced with mocked `/proc` entries

The existing parsing approach:

```python
.read_text().rsplit(")", 1)[1].split()
```

correctly handles ordinary process names containing additional closing parentheses and embedded newlines. I verified those cases.

The state field and process-group field are also indexed correctly.

The problem is decoding the entire process name as text.

A non-UTF-8 process name can cause `_run_pids()` to skip the process because `UnicodeDecodeError` is a `ValueError`. `marked_runs()` does not catch `ValueError`, so the same condition can abort orphan cleanup.

Environment parsing correctly compares complete NUL-delimited entries, including an entry with no final NUL. Linux documents that `/proc/<pid>/environ` represents the initial environment and has access restrictions. [Linux proc_pid_environ documentation](https://man7.org/linux/man-pages/man5/proc_pid_environ.5.html)

### Minimal fix

Parse the `stat` suffix as bytes.

```python
fields = (entry / "stat").read_bytes().rsplit(b")", 1)[1].split()
if fields[0] == b"Z":
    continue
```

Validate field count, process-group identity, and canonical run-marker UUIDs. Distinguish disappearance from inaccessible or malformed metadata.

---

## n01 — Documentation overstates established guarantees

**Severity:** `NIT`  
**Location:** A:5–7, 194, 261, 306–310, 554–557

Several comments imply stronger guarantees than the implementation establishes.

Examples include:

- Reaching every descendant through `start_new_session`.
- Establishing that nothing survives through process scanning.
- Guaranteeing that nothing unredacted reaches storage.
- Treating `flush()` as durable persistence.
- Describing five checked Prime fields while enumerating additional startup properties.

### Minimal fix

Document the distinction between process-group signalling, best-effort process discovery, authoritative container teardown, redaction coverage, and filesystem durability.

If crash-durable event persistence is required, establish an explicit synchronization or transactional persistence policy.

---

# 6. Protocol and hardening assessment

| Control | Location | Assessment |
|---|---|---|
| Argument-list process launch | A:253–262 | Present. No direct shell-string execution |
| Separate process session | A:261 | Correct for initial process-group isolation |
| Restricted inherited environment | A:37–39, 241 | Present. Explicit worker overrides remain trusted inputs |
| Prime RPC mode | A:578–590 | Present |
| Prime `--no-self-refine` | A:588 | Present |
| Prime session directory | A:586–587; S:158–181 | Present with launcher path remapping |
| Claude `--setting-sources=` | A:421 | Present. Pinned-version semantics require live qualification |
| Claude `--strict-mcp-config` | A:423 | Present |
| Claude hooks disabled | A:438 | Present |
| Claude `--max-budget-usd` | A:425 | Present. Insufficient for cumulative hard enforcement |
| Claude credential-source check | A:468–473 | Incomplete |
| Prime credential-source check | A:125–126 | Absent |
| Claude allowed-tool enforcement | A:430–431 | Insufficient |
| Prime allowed-tool enforcement | A:578–590 | Absent |
| Exact model and version comparison | K:163–175 | Present for reported values |
| Session identity comparison | A:285–286 | Present |
| Mandatory stale-child evidence | K:173–174 | Incomplete |
| Event artifact leaf symlink protection | A:248–251 | Present |
| Settings leaf symlink protection | A:435–445 | Present |
| Container CPU, memory, and PID limits | S:230–253 | Present in generated Docker arguments |
| Container removal and re-query | S:560–570 | Present |
| Independent verification | C:802–850 | Present, subject to lifecycle findings |

### Symlink assessment

The R0-012 changes materially improve the original artifact placement.

`events.jsonl` and `controller-settings.json` are located outside the worker-writable session directory. Both use `O_NOFOLLOW`. The launcher additionally checks and mounts the controller settings file read-only.

I found no demonstrated direct leaf-symlink overwrite against those two files in the intended sandbox configuration.

Residual hardening should include trusted parent-directory ownership, descriptor-relative opening, regular-file validation, restrictive permissions, and refusal of unexpected hard links or special files.

These are defense-in-depth improvements under the documented mount boundary.

### Zombie handling assessment

The implementation correctly excludes zombie processes when checking live descendants and uses `proc.poll()` to reap its immediate child during teardown.

That behavior should be retained.

A zombie alone is not evidence of a surviving executable worker. Conversely, finding no visible process is insufficient evidence that a separately managed container has terminated.

### Real protocol qualification

`docs/ai/prime-worker-adapter.md`:87–95 explicitly records that the Prime event names and startup fields are assumed.

The fake harness implements those same assumptions.

The existing conformance tests therefore demonstrate consistency between the adapter and its fixture. They do not independently qualify the real Prime RPC protocol.

Real Claude and Prime protocol captures remain necessary before declaring the profiles qualified.

---

# 7. Existing test coverage and gaps

The existing suite provides useful positive coverage.

| Existing coverage | Location |
|---|---|
| Shared adapter success and usage | T:282–301 |
| Event-file symlink refusal | T:303–325 |
| Handshake mismatches | T:327–336 |
| Subscription source mismatch | T:338–343 |
| Marked escaped descendants | T:345–355 |
| Rate limits and children | T:357–372 |
| Prime self-refinement argument | T:374–376 |
| Subscription approval boundary | T:468–502 |
| Resume and rerouting | T:551–592 |
| Child and wall limits | T:602–611 |
| Cancellation and lease recovery | T:613–646 |
| Failed sandbox stop on successful completion | T:758–763 |
| Handshake cleanup | T:765–778 |
| Usage thresholds | T:827–833 |
| Controller and worker kill drills | T:848–907 |

However, `fake_harness.py`:34–77 always produces a structurally valid startup object for its ordinary scenarios. Its hang scenario at F:152–157 also retains the inherited run marker.

These fixtures do not cover many of the failure modes identified in this review.

## Required adversarial regression matrix

| Test | Expected result |
|---|---|
| Oversized unterminated stdout | Bounded memory and controlled failure |
| Continuous valid event flood | Responsive cancellation and bounded queue |
| Invalid UTF-8 | Prompt protocol failure and verified cleanup |
| Excessive JSON nesting | Controlled rejection |
| Closed stdout with live worker | No unlimited wait |
| Blocked stdin during startup | Bounded handshake failure |
| Broken opening pipe | No worker or descriptor leak |
| Raw artifact write failure | Terminal failure |
| Reader shutdown race | No uncaught thread exception |
| Failed cancellation teardown | Ownership retained and cleanup pending |
| Failed timeout teardown | No replacement worker |
| Stale PID or PGID | No unrelated signal |
| Malformed process names | Reliable orphan scanning |
| Concurrent controller launch | Exactly one authorized attempt |
| Controller death before launch persistence | No duplicate session |
| Lease expiry during handshake | Stale owner cannot continue |
| Missing credential source | Fail closed |
| Unknown credential class | Refused before launch |
| Missing or malformed Prime children | Handshake rejected |
| Invalid nested message types | Controlled failure |
| Negative and Boolean counters | Rejected |
| Non-finite monetary values | Rejected |
| Interleaved actor message IDs | Correct accounting |
| Duplicate child creation | Rejected |
| Limit followed by success | `BUDGET_EXHAUSTED` |
| Error followed by success | `WORKER_FAILED` |
| Child-scoped completion | Root remains active |
| Credential canaries in every persistence field | No disclosure |
| Resume with unverified persistent state | Refused |
| Repeated recovery attempts | Cumulative budget remains enforced |

The tests should include explicit assertions for surviving processes, container membership, reader termination, descriptor ownership, final state, lease ownership, usage accuracy, and redacted persistence.

---

# 8. Verification performed

I loaded the reviewed adapter, contract, gateway, and redaction modules directly from Git objects into an isolated Python process. Selected controller methods were executed from the same commit with database and process dependencies mocked where appropriate.

The following probes produced concrete evidence.

| Probe | Result |
|---|---|
| Invalid UTF-8 from actual child process | Reader exception and empty queue |
| Actual child closing stdout before exit | `wait=0` blocked for 303 ms |
| 4,096 queued messages | Entire queue consumed in one drain |
| Simulated raw flush failure | Reader exited without terminal notification |
| Simulated concurrent raw closure | `AttributeError` |
| Simulated broken opening pipe | Cleanup skipped |
| Failed sandbox and process teardown | Controller requested `CANCELLED` |
| Empty process discovery | Group signal still attempted |
| Parentheses and newline in process name | Parsed correctly |
| Non-UTF-8 process name | Skipped or scanner exception |
| Negative and Boolean usage | Accepted |
| Non-finite costs | Invalid comparison or incorrect accounting |
| Invalid child depth | Accepted or uncaught exception |
| Cross-actor message IDs | Usage suppressed |
| Contradictory terminal events | Failure overwritten |
| Child-scoped Prime completion | Root marked finished |
| Credential canary in JSON key | Preserved in raw artifact |
| Credential canary in actor reference | Preserved in normalized actor |
| Standard launcher command | Correct credential placement |
| Alternative launcher shapes | Credential insertion missed or misplaced |

### Verification limitations

The following were not performed:

- Full Django/PostgreSQL integration suite.
- Real Claude Code or Prime Agent execution.
- Worker VM Docker/gVisor kill drills.
- Live credential-isolation testing.
- Large-scale memory exhaustion or destructive stress testing.
- Repository documentation regeneration or commits.

Resource-exhaustion findings were established through bounded probes and inspection of the unbounded allocation paths.

---

# 9. Recommended repair order

| Priority | Repairs |
|---|---|
| 1 | B01–B03. Establish exclusive worker ownership and verified teardown |
| 2 | B04–B06. Bound pipe operations, event ingestion, and reader lifecycle |
| 3 | B07–B08, M03–M05. Enforce terminal-state integrity and cumulative usage |
| 4 | B09–B10, M01–M02, M06. Repair credential handling, redaction, handshake, and resume isolation |
| 5 | Add the adversarial regression matrix and repeat independent review |
| 6 | Perform authorized Worker VM qualification and the real low-risk controller run |

No new third-party runtime dependency is inherently necessary for most of these repairs. Python's standard library, Linux process APIs, the existing container boundary, and the current database-backed controller provide the relevant foundations.

---

# 10. Definition of Done disposition

| Requirement | Review disposition |
|---|---|
| Independent inspection of `devctl/adapters.py` | **Performed** |
| Independent inspection against R0-012 head | **Performed** |
| Process-control security approval | **Withheld** |
| Independent review committed under evidence | Pending — read-only workspace |
| Cancellation and timeout reliably terminate all activity | **Failed** |
| Handshake fails closed on malformed evidence | **Failed** |
| Resource consumption remains bounded | **Failed** |
| Required usage accounting remains trustworthy | **Failed** |
| Credential redaction and isolation | **Failed** |
| Real low-risk end-to-end run | Outstanding |

**Final verdict: `REQUEST_CHANGES`.**

The existing implementation contains meaningful isolation improvements, including separate process sessions, controller-owned settings, leaf-symlink protection, independent verification, and explicit container teardown. The remaining defects affect the controller's ability to enforce its own security and resource boundaries.

Recording this review establishes that independent inspection occurred. It does not constitute approval of the process-control implementation or completion of the remaining R0-011 release requirements.
