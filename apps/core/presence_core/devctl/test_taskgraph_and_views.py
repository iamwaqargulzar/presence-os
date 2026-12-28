"""Regression tests for release readiness and the operator-only run endpoints."""

import json
import tempfile
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

from django.http import HttpRequest, HttpResponse
from django.test import Client, RequestFactory, SimpleTestCase, TransactionTestCase, tag

from presence_core.devctl import controller, git, views
from presence_core.devctl.contracts import State
from presence_core.devctl.models import DevelopmentRun
from presence_core.devctl.taskgraph import Task, TaskGraph, _exit_accepted, depends_on, read_task_graph
from presence_core.identity.models import Person

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@e",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@e",
}


def _make_repo(tmp: Path, files: dict[str, str]) -> Path:
    git.run(tmp, "init", "-q", "-b", "main")
    for rel, content in files.items():
        p = tmp / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    git.run(tmp, "add", "--all")
    git.run(tmp, "commit", "-q", "-m", "seed", env=_GIT_ENV)
    return tmp


class TaskGraphTests(SimpleTestCase):
    def test_ranges_preserve_order_and_skip_duplicates_and_self(self) -> None:
        for separator in (" through ", " Through ", " to ", " TO ", "-", " \u2013 ", " \u2014 "):
            with self.subTest(separator=separator):
                text = f"## Depends on\n- R1-008, R1-001{separator}R1-005 and R1-002.\nR1-006"
                self.assertEqual(
                    depends_on(text, task_id="R1-003"),
                    ("R1-008", "R1-001", "R1-002", "R1-004", "R1-005", "R1-006"),
                )
        # Backticked and line-wrapped ranges expand completely.
        self.assertEqual(
            depends_on("## Depends on\n- `R0-001` through `R0-003`.\n- R0-004 through\n  R0-006."),
            ("R0-001", "R0-002", "R0-003", "R0-004", "R0-005", "R0-006"),
        )

    def test_reversed_and_malformed_ranges_fail_closed(self) -> None:
        bad = (
            "## Depends on\n- R1-008 to R1-003.",
            "## Depends on\n- R0-001 through 009.",
            "## Depends on\n- R0-001-009.",
            "## Depends on\n- R0-001\u2013009.",
            "## Depends on\n- R0-001 through R0-9.",
            "## Depends on\n- R0-001 through nine.",
            "## Depends on\n- R2-001 through R3-005.",
            "## Depends on\n- **R0-001** through **R0-004**.",
            "## Depends on\n- R0-001 (base) through R0-004.",
            "## Depends on\n- R0-001 thru R0-004.",
        )
        for text in bad:
            with self.subTest(text=text), self.assertRaises(ValueError):
                depends_on(text)

    def test_exit_barrier_requires_merged_owner_accepted_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # An unaccepted/failed exit report does NOT satisfy R0-010; an unmerged MERGE_CANDIDATE does not either.
            _make_repo(
                root,
                {
                    "specs/R0/R0-001-base.md": "## Depends on\n- None.\n",
                    "specs/R0/R0-010-exit-audit.md": "## Depends on\n- R0-001.\n",
                    "specs/R1/R1-001-rbac.md": "## Depends on\n- R0-001.\n",
                    "evidence/R0/R0-001/report.md": "# Report\n",
                    "evidence/R0/R0-010/report.md": "# R0 Exit\n- Status: FAILED\n",
                    "evidence/R1/R0-010/report.md": "- Owner acceptance: ACCEPTED\n",  # wrong release folder ignored
                },
            )
            graph = read_task_graph(root, "main")
            self.assertEqual(graph.exit_tasks, frozenset({"R0-010"}))
            self.assertNotIn("R0-010", graph.reported)
            # Even if R0-010 has a MERGE_CANDIDATE run in DB, satisfied() excludes exit tasks until merged+accepted.
            self.assertNotIn("R0-010", graph.satisfied({"R0-010"}))
            self.assertFalse(set(graph.tasks["R1-001"].depends_on) <= graph.satisfied({"R0-010"}))

            # Ambiguous, template, conditional, blank-across-newline, or contradictory lines must NEVER unlock R1.
            rejected_reports = {
                "template": "Owner acceptance: ACCEPTED / REJECTED (choose one)\n",
                "conditional": "Owner acceptance: accepted only after fixes; NOT YET\n",
                "blank_then_accepted_risks": "Owner acceptance:\nAccepted risks: none\n",
                "contradictory": "Owner acceptance: ACCEPTED\nOwner acceptance: REJECTED\n",
                "contradictory_bold": "Owner acceptance: ACCEPTED\n**Owner acceptance**: REJECTED\n",
                "contradictory_quote": "Owner acceptance: ACCEPTED\n> Owner acceptance: REJECTED\n",
                "lowercase": "Owner acceptance: accepted\n",
            }
            for label, body in rejected_reports.items():
                with self.subTest(rejected=label):
                    (root / "evidence/R0/R0-010/report.md").write_text(body, encoding="utf-8")
                    git.run(root, "add", "--all")
                    git.run(root, "commit", "-q", "-m", f"reject {label}", env=_GIT_ENV)
                    self.assertNotIn("R0-010", read_task_graph(root, "main").reported)

            # Once the merged exit report carries exactly one unambiguous ACCEPTED line, R1-001 opens.
            for label, body in {
                "plain": "Owner acceptance: ACCEPTED\n",
                "dated": "# R0 Exit\n- Owner acceptance: ACCEPTED (2026-12-22)\n",
            }.items():
                with self.subTest(accepted=label):
                    (root / "evidence/R0/R0-010/report.md").write_text(body, encoding="utf-8")
                    git.run(root, "add", "--all")
                    git.run(root, "commit", "-q", "-m", f"accept {label}", env=_GIT_ENV)
                    accepted = read_task_graph(root, "main")
                    self.assertIn("R0-010", accepted.reported)
                    self.assertTrue(set(accepted.tasks["R1-001"].depends_on) <= accepted.satisfied(set()))

    def test_exit_acceptance_ignores_comments_and_code_blocks(self) -> None:
        rejected = (
            "<!-- Owner acceptance: ACCEPTED -->\n",
            "<!-- report text\nOwner acceptance: ACCEPTED\n-->\n",
            "<!-- unclosed comment\nOwner acceptance: ACCEPTED\n",
            "Owner <!-- -->acceptance: ACCEPTED\n",
            "```md\nOwner acceptance: ACCEPTED\n```\n",
            "```\n```~\nOwner acceptance: ACCEPTED\n```\n",
            "~~~\nOwner acceptance: ACCEPTED\n~~~\n",
            "    Owner acceptance: ACCEPTED\n",
            "\tOwner acceptance: ACCEPTED\n",
        )
        for body in rejected:
            with self.subTest(body=body):
                self.assertFalse(_exit_accepted(body))
        for body in (
            "Owner acceptance: ACCEPTED\n",
            "- Owner acceptance: ACCEPTED\n",
            "**Owner acceptance:** ACCEPTED\n",
            "```\n<!--\n```\nOwner acceptance: ACCEPTED\n",
        ):
            with self.subTest(accepted=body):
                self.assertTrue(_exit_accepted(body))

    def test_exit_detection_rejects_ambiguous_missing_or_skipped_exits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_repo(
                root,
                {
                    "specs/R0/R0-001-flexitime.md": "## Depends on\n- None.\n",
                    "specs/R1/R1-001-rbac.md": "## Depends on\n- R0-001.\n",
                },
            )
            # "flexitime" must NOT match exit; R1 exists without an R0 exit spec -> fails closed.
            with self.assertRaises(ValueError):
                read_task_graph(root, "main")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_repo(
                root,
                {
                    "specs/R0/R0-010-exit-audit.md": "## Depends on\n- None.\n",
                    "specs/R0/R0-011-extra-exit.md": "## Depends on\n- None.\n",
                },
            )
            with self.assertRaises(ValueError):
                read_task_graph(root, "main")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_repo(
                root,
                {
                    "specs/R0/R0-010-exit-audit.md": "## Depends on\n- None.\n",
                    "specs/R2/R2-001-future.md": "## Depends on\n- R0-010.\n",
                },
            )
            # Skipped R1 (no R1 exit spec to gate R2) -> fails closed.
            with self.assertRaises(ValueError):
                read_task_graph(root, "main")
        # Direct TaskGraph.satisfied unit verification.
        g = TaskGraph(tasks={"R0-010": Task("R0-010", "", ())}, reported=set(), exit_tasks=frozenset({"R0-010"}))
        self.assertEqual(g.satisfied({"R0-010", "R0-001"}), {"R0-001"})

    def test_deferred_lines_and_future_sentences(self) -> None:
        text = """## Depends on
- R0-006 provides audit. If it is not merged yet, use a shim.
- R0-004 and R0-005. IF THOSE MERGE LATER, wire them in then.
- R1-004, R1-007 and R1-008 are later in the task order.
- R2-011. Later reads R2-014. Uses R1-001.
- later uses R2-015.
## Invariants
R2-010
"""
        self.assertEqual(depends_on(text), ("R2-011", "R1-001"))

    def test_repository_dependencies_and_release_barriers(self) -> None:
        graph = read_task_graph(Path(__file__).resolve().parents[4], "HEAD")
        order = graph.order()
        self.assertCountEqual(order, graph.tasks.keys())
        for release_number, count in enumerate((12, 13, 17, 14)):
            expected = {f"R{release_number}-{number:03}" for number in range(1, count + 1)}
            self.assertLessEqual(expected, graph.tasks.keys())
        positions = {task_id: index for index, task_id in enumerate(order)}
        exits = {"R1": "R0-010", "R2": "R1-010", "R3": "R2-017"}
        self.assertEqual(graph.tasks["R0-010"].depends_on, tuple(f"R0-{n:03}" for n in (*range(1, 10), 11, 12)))
        self.assertIn("R0-011", graph.reported)
        without_exit = graph.reported - {"R0-010"}
        for task in graph.tasks.values():
            with self.subTest(task=task.id):
                for dependency in task.depends_on:
                    self.assertLess(positions[dependency], positions[task.id])
                release = task.id.split("-")[0]
                if release in exits:
                    self.assertEqual(task.depends_on.count(exits[release]), 1)
                if release == "R1":
                    self.assertFalse(set(task.depends_on) <= without_exit)


@tag("integration")
class TaskPlanDatabaseTests(TransactionTestCase):
    databases = {"default", "migrator"}

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "repo"
        self.root.mkdir()
        self.config = controller.Config(
            repo=self.root, work_root=Path(self.tmp.name) / "runs", harness_commands={}, gate_policies={}
        )
        self.run_ids: list[uuid.UUID] = []

    def tearDown(self) -> None:
        DevelopmentRun.objects.using("migrator").filter(id__in=self.run_ids).delete()
        self.tmp.cleanup()

    def create_run(self, task_id: str, start: str, *, candidate: str | None = None) -> DevelopmentRun:
        run = DevelopmentRun.objects.create(
            task_id=task_id,
            spec_path=f"specs/R9/{task_id}-fixture.md",
            spec_sha256="0" * 64,
            authority_revision={},
            base_ref="main",
            start_commit=start,
            controller_id="test",
            controller_version="test",
            execution_profile_id="test",
            profile_revision=1,
            gate_policy_id="test",
            gate_policy_revision=1,
            started_by="operator:test",
            state=State.PLANNED,
        )
        self.run_ids.append(run.id)
        if candidate:
            self.finish_candidate(run, candidate)
        return run

    def finish_candidate(self, run: DevelopmentRun, candidate: str) -> None:
        lifecycle = (
            State.READY,
            State.LEASED,
            State.WORKSPACE_READY,
            State.WORKER_RUNNING,
            State.VERIFYING,
            State.REVIEWING,
            State.INTEGRATING,
        )
        ctl = controller.Controller(self.config)
        for state in lifecycle:
            run.refresh_from_db()
            ctl._move(run, state)
        run.refresh_from_db()
        ctl._move(
            run,
            State.MERGE_CANDIDATE,
            result={"gates": [{"exit_code": 0}], "candidate": {"commit": candidate}},
        )

    def test_dependency_candidate_waits_then_blocks_stale_or_ready_when_pinned_after_merge(self) -> None:
        _make_repo(
            self.root,
            {
                "specs/R9/R9-001-fixture.md": "## Depends on\n- nothing\n",
                "specs/R9/R9-002-next.md": "## Depends on\n- R9-001\n",
            },
        )
        start = git.rev_parse(self.root, "main")
        candidate = self.root / "candidate"
        git.run(self.root, "worktree", "add", "-b", "candidate", str(candidate), start)
        (candidate / "dependency.py").write_text("ready = True\n", encoding="utf-8")
        git.run(candidate, "add", "dependency.py")
        git.run(candidate, "commit", "-q", "-m", "dependency", env=_GIT_ENV)
        candidate_commit = git.rev_parse(candidate, "HEAD")
        dep = self.create_run("R9-001", start, candidate=candidate_commit)
        dependent = self.create_run("R9-002", start)
        cfg = controller.Config(
            repo=self.root, work_root=Path(self.tmp.name) / "runs", harness_commands={}, gate_policies={}
        )

        controller.Controller(cfg)._plan(dependent)
        dependent.refresh_from_db()
        self.assertEqual(dependent.state, "PLANNED")
        self.assertEqual(dependent.state_reason, "waiting:R9-001")

        git.run(self.root, "merge", "--ff-only", "candidate", env=_GIT_ENV)
        controller.Controller(cfg)._plan(dependent)
        dependent.refresh_from_db()
        self.assertEqual((dependent.state, dependent.state_reason), ("BLOCKED", "dependency_base_stale"))

        submitted_after_merge = self.create_run("R9-002", git.rev_parse(self.root, "main"))
        controller.Controller(cfg)._plan(submitted_after_merge)
        submitted_after_merge.refresh_from_db()
        self.assertEqual(submitted_after_merge.state, "READY")
        dep.refresh_from_db()
        self.assertEqual(dep.state, State.MERGE_CANDIDATE)

    def test_exit_report_merged_after_submission_blocks_r1_run(self) -> None:
        _make_repo(
            self.root,
            {
                "specs/R0/R0-010-exit-audit.md": "## Depends on\n- nothing\n",
                "specs/R1/R1-001-fixture.md": "## Depends on\n- R0-001\n",
            },
        )
        start = git.rev_parse(self.root, "main")
        dependent = self.create_run("R1-001", start)
        report = self.root / "evidence/R0/R0-010/report.md"
        report.parent.mkdir(parents=True)
        report.write_text("Owner acceptance: ACCEPTED\n", encoding="utf-8")
        git.run(self.root, "add", "evidence/R0/R0-010/report.md")
        git.run(self.root, "commit", "-q", "-m", "accept exit", env=_GIT_ENV)
        controller.Controller(self.config)._plan(dependent)
        dependent.refresh_from_db()
        self.assertEqual((dependent.state, dependent.state_reason), ("BLOCKED", "dependency_base_stale"))

    def test_long_missing_dependency_reason_fits_database_column(self) -> None:
        dependencies = "R9-010 through R9-045"
        _make_repo(
            self.root,
            {"specs/R9/R9-001-fixture.md": f"## Depends on\n- {dependencies}\n"},
        )
        run = self.create_run("R9-001", git.rev_parse(self.root, "main"))
        controller.Controller(self.config)._plan(run)
        run.refresh_from_db()
        self.assertEqual(run.state, "PLANNED")
        self.assertLessEqual(len(run.state_reason), 200)
        self.assertTrue(run.state_reason.endswith("..."))


class OperatorViewTests(SimpleTestCase):
    def setUp(self) -> None:
        self.factory = RequestFactory()
        self.run_id = uuid.uuid4()
        self.operator = Person(is_operator=True)
        self.actor = f"operator:{self.operator.pk}"
        self.payload = {"task_id": "R0-012", "execution_profile_id": "profile", "allowed_paths": ["infra/*"]}

    def post(self, body: bytes) -> HttpRequest:
        request = self.factory.post("/", body, content_type="application/json")
        request.user = self.operator
        return request

    def assert_error(self, response: HttpResponse, status: int, error: str) -> None:
        self.assertEqual(response.status_code, status)
        self.assertEqual(json.loads(response.content), {"error": error})

    def test_all_endpoints_require_an_authenticated_active_operator(self) -> None:
        for user in (
            Mock(is_authenticated=False, is_active=True, is_operator=True),
            Person(is_operator=False),
            Person(is_operator=True, is_active=False),
        ):
            with self.subTest(user=user):
                post = self.post(b"{")
                get = self.factory.get("/")
                post.user = get.user = user
                self.assert_error(views.submit(post), 403, "forbidden")
                self.assert_error(views.detail(get, self.run_id), 403, "forbidden")
                self.assert_error(views.cancel(post, self.run_id), 403, "forbidden")
                self.assert_error(views.resume(post, self.run_id), 403, "forbidden")

    def test_invalid_json_and_non_objects(self) -> None:
        for body in (b"{", b"\xff", b"null", b"[]", b'"string"', b"1"):
            with self.subTest(body=body):
                self.assert_error(views.submit(self.post(body)), 400, "invalid_request")
                self.assert_error(views.resume(self.post(body), self.run_id), 400, "invalid_request")
        self.assert_error(views.submit(self.post(b"")), 400, "invalid_request")

    def test_submission_requires_both_ids(self) -> None:
        for field in ("task_id", "execution_profile_id"):
            body = self.payload.copy()
            del body[field]
            with self.subTest(missing=field):
                self.assert_error(views.submit(self.post(json.dumps(body).encode())), 400, "invalid_request")

    def test_invalid_fields_and_unknown_keys(self) -> None:
        invalid: dict[str, tuple[object, ...]] = {
            "task_id": ("", "  ", "R0\x00-012", None, 123),
            "execution_profile_id": ("", "\t", "p\x00", None, [], False),
            "gate_policy_id": ("", "g\x00", None, 1),
            "allowed_paths": (
                "infra/*",
                None,
                {},
                ["infra/*", 3],
                [""],
                ["  "],
                ["../etc/passwd"],
                ["/abs/path"],
                ["a\x00b"],
                ["x" * 257],
                ["a"] * 101,
            ),
        }
        for field, values in invalid.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    body = json.dumps(self.payload | {field: value}).encode()
                    self.assert_error(views.submit(self.post(body)), 400, "invalid_request")
        # Lone surrogate encoded via JSON \ud800 is rejected as 400 (review m4).
        self.assert_error(
            views.submit(self.post(b'{"task_id":"R0-012","execution_profile_id":"\\ud800"}')),
            400,
            "invalid_request",
        )
        # Unknown keys fail fast (review n4).
        self.assert_error(
            views.submit(self.post(json.dumps(self.payload | {"allowed_path": ["x"]}).encode())),
            400,
            "invalid_request",
        )
        self.assert_error(
            views.resume(self.post(b'{"unknown": "x"}'), self.run_id),
            400,
            "invalid_request",
        )

    def test_http_methods_and_csrf_enforced(self) -> None:
        # Patch _operator so ONLY CSRF middleware can return 403; @csrf_exempt would instead reach the view (400).
        with patch.object(views, "_operator", return_value=self.actor):
            enforced = Client(enforce_csrf_checks=True)
            self.assertEqual(enforced.get("/api/dev/runs").status_code, 405)
            csrf_denied = enforced.post("/api/dev/runs", b"{}", content_type="application/json")
            self.assertEqual(csrf_denied.status_code, 403)
            self.assertNotEqual(csrf_denied.headers.get("Content-Type"), "application/json")
            self.assertNotIn(b'"forbidden"', csrf_denied.content)
            # Same request without CSRF check reaches the view and fails body validation (400).
            bypassed = Client(enforce_csrf_checks=False).post("/api/dev/runs", b"{}", content_type="application/json")
            self.assertEqual(bypassed.status_code, 400)

    def test_allowed_paths_accepted_boundaries(self) -> None:
        boundary_payload = self.payload | {"allowed_paths": ["x" * 256] + [f"dir/f{i}.py" for i in range(99)]}
        with (
            patch.object(controller.Config, "from_settings"),
            patch.object(controller, "submit") as submit,
            patch.object(controller, "run_report", return_value={"id": str(self.run_id)}),
        ):
            response = views.submit(self.post(json.dumps(boundary_payload).encode()))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(submit.call_args.kwargs["allowed_paths"]), 100)

    def test_invalid_task_graph_maps_to_refused_and_waiting_reason(self) -> None:
        cfg = controller.Config(repo=Path("unused"), work_root=Path("unused"), harness_commands={}, gate_policies={})
        with patch.object(controller, "read_task_graph", side_effect=ValueError("bad range")):
            with self.assertRaises(controller.Refused) as caught:
                controller.submit(
                    cfg,
                    task_id="R0-012",
                    execution_profile_id="p",
                    gate_policy_id="r0-default",
                    started_by=self.actor,
                    allowed_paths=["infra/*"],
                )
            self.assertEqual(caught.exception.reason, "invalid_task_graph")
            run = Mock(id=self.run_id, base_ref="main", task_id="R0-012")
            with patch.object(DevelopmentRun.objects, "filter") as qs:
                controller.Controller(cfg)._plan(run)
                qs.assert_called_once_with(id=self.run_id)
                qs.return_value.update.assert_called_once_with(state_reason="waiting:invalid_task_graph")
            with self.assertRaises(controller.Refused) as caught_ready:
                controller.Controller(cfg).register_task_graph("main")
            self.assertEqual(caught_ready.exception.reason, "invalid_task_graph")

    def test_operator_submits_and_receives_report(self) -> None:
        report = {"id": str(self.run_id)}
        with (
            patch.object(controller.Config, "from_settings") as config,
            patch.object(controller, "submit") as submit,
            patch.object(controller, "run_report", return_value=report) as run_report,
        ):
            response = views.submit(self.post(json.dumps(self.payload).encode()))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(json.loads(response.content), report)
            submit.assert_called_once_with(
                config.return_value, **self.payload, gate_policy_id="r0-default", started_by=self.actor
            )
            run_report.assert_called_once_with(submit.return_value)

    def test_operator_reads_cancels_and_resumes(self) -> None:
        get = self.factory.get("/")
        get.user = self.operator
        with (
            patch.object(DevelopmentRun.objects, "get") as lookup,
            patch.object(controller, "request_cancel") as cancel,
            patch.object(controller, "requeue") as requeue,
            patch.object(controller, "run_report", return_value={}) as report,
        ):
            self.assertEqual(views.detail(get, self.run_id).status_code, 200)
            lookup.assert_called_once_with(id=self.run_id)
            report.assert_called_with(lookup.return_value)
            self.assertEqual(views.cancel(self.post(b""), self.run_id).status_code, 200)
            cancel.assert_called_once_with(self.run_id, self.actor)
            report.assert_called_with(cancel.return_value)
            request = self.post(b'{"execution_profile_id":"other"}')
            self.assertEqual(views.resume(request, self.run_id).status_code, 200)
            requeue.assert_called_once_with(self.run_id, self.actor, "other")
            report.assert_called_with(requeue.return_value)
            self.assertEqual(views.resume(self.post(b"{}"), self.run_id).status_code, 200)
            requeue.assert_called_with(self.run_id, self.actor, None)
            self.assertEqual(views.resume(self.post(b""), self.run_id).status_code, 200)
            requeue.assert_called_with(self.run_id, self.actor, None)

    def test_not_found_and_refused(self) -> None:
        get = self.factory.get("/")
        get.user = self.operator
        with patch.object(DevelopmentRun.objects, "get", side_effect=DevelopmentRun.DoesNotExist):
            self.assert_error(views.detail(get, self.run_id), 404, "not_found")
        with patch.object(controller, "request_cancel", side_effect=controller.Refused("state:CANCELLED")):
            self.assert_error(views.cancel(self.post(b""), self.run_id), 409, "state:CANCELLED")
