"""E-028 and E-029: overlapping paths and parallel migrations never hold leases at the same time."""

import threading
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from fnmatch import fnmatchcase
from itertools import product
from pathlib import Path
from typing import Any
from unittest import mock

from django.db import connections, transaction
from django.test import SimpleTestCase, tag
from django.utils import timezone

from presence_core.devctl import controller as dc
from presence_core.devctl import git, lanes
from presence_core.devctl.contracts import State
from presence_core.devctl.models import DevelopmentEvent, DevelopmentRun, TaskLease, UsageRecord
from presence_core.devctl.tests import FIXTURE_ENV, OWNER, PRIME, FixtureMixin

CORE_MIGRATIONS = "apps/core/presence_core/migrations/*"
IDENTITY_MIGRATIONS = "apps/core/presence_core/identity/migrations/*"
DEVCTL = "apps/core/presence_core/devctl/*"
AI = "apps/core/presence_core/ai/*"


class PatternTests(SimpleTestCase):
    def test_patterns_intersect(self) -> None:
        cases = [
            ("calc.py", "calc.py", True),
            ("calc.py", "other.py", False),
            ("calc.py", "calc.pyi", False),
            ("Calc.py", "calc.py", False),  # case-sensitive
            ("apps/*", "apps/core/devctl/git.py", True),  # * crosses /
            ("a?c", "abc", True),
            ("a?c", "a/c", True),
            ("a?c", "ac", False),
            ("[abc]x", "bx", True),
            ("[abc]x", "dx", False),
            ("[!abc]x", "dx", True),
            ("[!abc]x", "bx", False),
            ("[a-m]", "[k-z]", True),
            ("[a-m]", "[n-z]", False),
            ("[a-z]", "[!a-z]", False),
            ("[!a]", "[!b]", True),
            ("[a-]", "-", True),  # a trailing - is literal
            ("[z-a]", "*", False),  # an empty range matches nothing
            ("x*", "x[z-a]", False),
            ("[]a]", "]", True),  # a leading ] is literal
            ("[]a]", "b", False),
            ("[!]a]", "]", False),
            ("[!]a]", "b", True),
            ("[abc", "[abc", True),  # an unclosed [ is literal
            ("[abc", "a", False),
            ("[!]", "[!]", True),
            ("[!]", "x", False),
            ("apps/core/*.py", "apps/core/devctl/*", True),
            ("a*c", "a*b*c", True),
            ("*a", "b*", True),
            ("*a", "*b", False),
            ("a*", "b*", False),
            (DEVCTL, AI, False),
            ("*.py", "*.ts", False),
            ("*", "anything/at/all", True),
            ("*", "*", True),
            ("", "", False),  # only the empty string, which is no path
            ("*", "", False),
            ("apps\\core\\*", "apps/core/x.py", True),  # normalized separators
            ("a\\b", "a\\b", True),
        ]
        for a, b, expected in cases:
            with self.subTest(a=a, b=b):
                self.assertIs(lanes.patterns_intersect(a, b), expected)
                self.assertIs(lanes.patterns_intersect(b, a), expected)

    def test_agrees_with_fnmatchcase_on_every_short_name(self) -> None:
        patterns = ["*", "a*", "*b", "a?", "?b*", "[ab]", "[!a]*", "[]a]?", "[!]]", "[a", "a*b*", "[a-b]b", "[b-a]"]
        names = ["".join(chars) for n in range(1, 5) for chars in product("ab][", repeat=n)]
        for a, b in product(patterns, repeat=2):
            with self.subTest(a=a, b=b):
                witness = any(fnmatchcase(n, a) and fnmatchcase(n, b) for n in names)
                self.assertIs(lanes.patterns_intersect(a, b), witness)

    def test_oversized_patterns_fail_closed(self) -> None:
        long = "a" * (lanes.MAX_PATTERN_LENGTH + 1)
        self.assertTrue(lanes.patterns_intersect(long, "b"))
        self.assertTrue(lanes.patterns_intersect("b", long))
        half = lanes.MAX_PATTERN_LENGTH // 2
        self.assertFalse(lanes.patterns_intersect("*a" * half, "*b" * half))  # the largest table is still exact

    def test_paths_overlap(self) -> None:
        self.assertTrue(lanes.paths_overlap([], [DEVCTL]))
        self.assertTrue(lanes.paths_overlap([DEVCTL], []))
        self.assertTrue(lanes.paths_overlap(["docs/*", DEVCTL], ["apps/core/*"]))
        self.assertFalse(lanes.paths_overlap(["docs/*", DEVCTL], [AI, "apps/web/*"]))

    def test_malformed_paths_fail_closed(self) -> None:
        malformed: list[Any] = [None, 42, "docs/*", b"docs/*", {"docs/*": 1}, [None], ["docs/*", ""], [" "], ["\0"]]
        for paths in malformed:
            with self.subTest(paths=paths):
                with self.assertRaises(ValueError):
                    lanes.validate_allowed_paths(paths)
                self.assertTrue(lanes.paths_overlap(paths, [AI]))
                self.assertTrue(lanes.paths_overlap([AI], paths))
                self.assertEqual(lanes.migration_lanes(paths), {"schema:public"})
        self.assertEqual(lanes.validate_allowed_paths(("docs/*", AI)), ["docs/*", AI])


class LaneTests(SimpleTestCase):
    def test_migration_lanes(self) -> None:
        schema: list[list[str]] = [
            [],
            [CORE_MIGRATIONS],
            ["apps/core/presence_core/identity/migrations/0004.py"],
            ["infra/postgres/*"],
            ["apps/core/billing/migrations/*"],  # a new app
            ["apps/core/billing/Migrations/*"],
            ["db/seed.SQL"],
            ["apps/core/*"],
            ["*"],
            ["docs/*", CORE_MIGRATIONS],
            ["shop/migra[t]ions/0001_a.py"],
            ["shop/m*/0001_a.py"],
            ["foo/*.s[q]l"],
            ["foo/schema.s?l"],
        ]
        for paths in schema:
            with self.subTest(paths=paths):
                self.assertEqual(lanes.migration_lanes(paths), {"schema:public"})
        for path in (DEVCTL, DEVCTL + ".py", "apps/web/*", "docs/*", "shop/*"):
            with self.subTest(path=path):
                self.assertEqual(lanes.migration_lanes([path]), frozenset())
        self.assertEqual(
            lanes.find_lease_conflict(
                "me", ["shop/migra[t]ions/0001_a.py"], [("other", ["shop/migra[t]ions/0001_b.py"])]
            ),
            "waiting:migration_lane:schema:public:other",
        )

    def test_is_migration_path(self) -> None:
        for path, expected in (
            ("shop/migrations/0001.py", True),
            ("shop/migrations", True),
            ("./shop//migrations/", True),
            ("shop\\Migrations\\0001.py", True),
            ("infra/postgres/roles.sh", True),
            ("db/seed.SQL", True),
            ("shop/migrations.py", False),
            ("shop/models.py", False),
        ):
            with self.subTest(path=path):
                self.assertIs(lanes.is_migration_path(path), expected)

    def test_find_lease_conflict(self) -> None:
        active: list[tuple[str, Sequence[str]]] = [("c", ["infra/postgres/*"]), ("b", [CORE_MIGRATIONS]), ("a", [AI])]
        # The migration lane is reported first although "a" sorts first and overlaps.
        self.assertEqual(
            lanes.find_lease_conflict("me", [AI, IDENTITY_MIGRATIONS], active),
            "waiting:migration_lane:schema:public:b",
        )
        self.assertEqual(lanes.find_lease_conflict("me", [AI], active), "waiting:path_overlap:a")
        overlapping: list[tuple[str, Sequence[str]]] = [("z", [AI]), ("y", [AI])]
        for order in (overlapping, overlapping[::-1]):
            self.assertEqual(lanes.find_lease_conflict("me", [AI], order), "waiting:path_overlap:y")
        self.assertIsNone(lanes.find_lease_conflict("me", [DEVCTL], active))
        self.assertIsNone(lanes.find_lease_conflict("me", ["*"], []))
        self.assertEqual(len(lanes.find_lease_conflict("me", ["*"], [("x" * 300, ["*"])]) or ""), 200)
        self.assertEqual(len(lanes.LaneConflict("x" * 300).reason), 200)


class DiscoveryTests(FixtureMixin):
    def test_discovers_migration_directories_at_the_commit(self) -> None:
        for name in ("shop/migrations/0001.py", "shop/[id]/migrations/sub/0001.py", "shop/migrations.py"):
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / name).write_text("")
        git.run(self.repo, "add", "--all")
        git.run(self.repo, "commit", "-q", "-m", "migrations", env=FIXTURE_ENV)
        found = lanes.discover_migration_globs(self.repo, "main")
        self.assertEqual(
            set(found) - set(lanes.DEFAULT_MIGRATION_GLOBS), {"shop/migrations/*", "shop/[[]id]/migrations/*"}
        )
        self.assertEqual(lanes.migration_lanes(["shop/*"], migration_globs=found), {"schema:public"})
        nothing_to_read: list[tuple[Path | None, str | None]] = [(None, "main"), (self.repo, None)]
        for repo, commit in nothing_to_read:
            with self.subTest(repo=repo, commit=commit):
                self.assertEqual(lanes.discover_migration_globs(repo, commit), lanes.DEFAULT_MIGRATION_GLOBS)
        with self.assertRaises(git.GitError):
            lanes.discover_migration_globs(self.repo, "0" * 40)

    def test_undeclared_migration_files(self) -> None:
        def undeclared(changed: list[str], allowed: list[str], commit: str = "main") -> list[str]:
            return lanes.undeclared_migration_files(changed, allowed, repo=self.repo, commit=commit)

        new = ["shop/models.py", "shop/migrations/0001.py", "shop/seed.sql"]
        self.assertEqual(undeclared(new, ["shop/*"]), new[1:])
        self.assertEqual(undeclared(new, ["shop/*", "shop/migrations/*"]), [])
        before = git.rev_parse(self.repo, "main")
        # Worker adds a symlink `shop/migrations -> schema` not present on the base commit -> caught as undeclared.
        self.assertEqual(
            undeclared(["shop/migrations", "shop/schema/0001_initial.py"], ["shop/*"], commit=before),
            ["shop/migrations"],
        )
        # Once `shop/migrations -> schema` is on the base commit, `shop/*` claims the lane;
        # unrelated paths still catch `shop/schema/*`.
        (self.repo / "shop/schema").mkdir(parents=True, exist_ok=True)
        (self.repo / "shop/schema/0001_initial.py").write_text("# fixture\n")
        (self.repo / "shop/migrations").symlink_to("schema", target_is_directory=True)
        git.run(self.repo, "add", "--all")
        git.run(self.repo, "commit", "-q", "-m", "symlink migration", env=FIXTURE_ENV)
        self.assertEqual(undeclared(["shop/migrations", "shop/schema/0001_initial.py"], ["shop/*"]), [])
        self.assertEqual(undeclared(["shop/schema/0001_initial.py"], ["docs/*"]), ["shop/schema/0001_initial.py"])
        for sample in (["shop/models.py"], new):
            with self.subTest(sample=sample), self.assertRaises(lanes.LaneConflict) as caught:
                undeclared(sample, ["shop/*"], "0" * 40)
            self.assertEqual(caught.exception.reason, "waiting:migration_discovery_failed")

    def test_is_ancestor_never_guesses(self) -> None:
        old = git.rev_parse(self.repo, "main")
        git.run(self.repo, "commit", "-q", "--allow-empty", "-m", "next", env=FIXTURE_ENV)
        self.assertTrue(lanes._is_ancestor(self.repo, old, "main"))
        self.assertFalse(lanes._is_ancestor(self.repo, "main", old))
        with self.assertRaises(git.GitError):
            lanes._is_ancestor(self.repo, "0" * 40, "main")

    def test_submit_refuses_malformed_paths(self) -> None:
        cases: list[tuple[Any, str]] = [
            ([], "no_allowed_paths"),
            ((), "no_allowed_paths"),
            ("*", "invalid_allowed_paths"),
            (42, "invalid_allowed_paths"),
            ([None], "invalid_allowed_paths"),
            (["docs/*", " "], "invalid_allowed_paths"),
            (["docs/\0"], "invalid_allowed_paths"),
        ]
        for paths, reason in cases:
            with self.subTest(paths=paths), self.assertRaises(dc.Refused) as caught:
                dc.submit(
                    self.config,
                    task_id="R9-001",
                    execution_profile_id=PRIME,
                    gate_policy_id="fixture",
                    started_by="operator:owner",
                    allowed_paths=paths,
                )
            self.assertEqual(caught.exception.reason, reason)


@tag("integration")
class LeaseLaneTests(FixtureMixin):
    # Not TestCase: leases must be committed for the other connection to see them, as in production.
    databases = {"default", "migrator"}

    def setUp(self) -> None:
        super().setUp()
        spec = self.repo / "specs/R9/R9-003-parallel.md"  # R9-002 depends on R9-001; this one can run beside it
        spec.write_text("# R9-003\n\n## Depends on\n- nothing\n\n## Goal\nParallel work.\n")
        git.run(self.repo, "add", "--all")
        git.run(self.repo, "commit", "-q", "-m", "parallel task", env=FIXTURE_ENV)

    def tearDown(self) -> None:
        ids = list(DevelopmentRun.objects.using(OWNER).filter(task_id__startswith="R9-").values_list("id", flat=True))
        for model in (DevelopmentEvent, UsageRecord, TaskLease):
            model.objects.using(OWNER).filter(run_id__in=ids).delete()
        DevelopmentRun.objects.using(OWNER).filter(id__in=ids).delete()
        try:
            super().tearDown()
        finally:
            connections.close_all()

    @classmethod
    def tearDownClass(cls) -> None:
        connections["default"].close()  # the runner closes only the migration alias before dropping the database
        super().tearDownClass()

    def submit(self, task: str, paths: Sequence[str]) -> DevelopmentRun:
        return dc.submit(
            self.config,
            task_id=task,
            execution_profile_id=PRIME,
            gate_policy_id="fixture",
            started_by="operator:owner",
            allowed_paths=paths,
        )

    def pair(self, first: Sequence[str], second: Sequence[str]) -> tuple[DevelopmentRun, DevelopmentRun]:
        return self.submit("R9-001", first), self.submit("R9-003", second)

    def merge(self, run: DevelopmentRun) -> None:
        run.refresh_from_db()
        candidate = run.result["candidate"]["commit"]
        git.run(self.repo, "merge", "-q", "--no-ff", "-m", "merge", candidate, env=FIXTURE_ENV)

    def assert_state(self, run: DevelopmentRun, state: State, reason: str) -> None:
        run.refresh_from_db()
        self.assertEqual((run.state, run.state_reason), (state, reason))

    def lease(self, ctl: dc.Controller, run: DevelopmentRun) -> None:
        self.assertEqual([ctl.step(run.id), ctl.step(run.id)], [State.READY, State.LEASED])

    def assert_waits(self, ctl: dc.Controller, run: DevelopmentRun, reason: str) -> None:
        self.assertEqual(ctl.run_until_settled(run.id, timeout=60), State.READY)
        self.assert_state(run, State.READY, reason)
        self.assertFalse(TaskLease.objects.filter(run=run).exists())

    def test_overlapping_paths_wait_for_the_lease(self) -> None:
        first, second = self.pair([DEVCTL], ["docs/*", "apps/core/presence_core/devctl/git.py"])
        ctl = dc.Controller(self.config)
        self.lease(ctl, first)
        self.assert_waits(ctl, second, f"waiting:path_overlap:{first.id}")
        dc.request_cancel(first.id, "operator:owner")
        self.assertEqual(ctl.step(first.id), State.CANCELLED)
        self.assertEqual(ctl.step(second.id), State.LEASED)

    def test_migration_lane_is_held_until_the_candidate_is_in_the_base(self) -> None:
        first, second = self.pair(["calc.py", CORE_MIGRATIONS], [IDENTITY_MIGRATIONS])
        ctl = dc.Controller(self.config)
        self.lease(ctl, first)
        self.assert_waits(ctl, second, f"waiting:migration_lane:schema:public:{first.id}")
        self.assertEqual(ctl.run_until_settled(first.id, timeout=60), State.MERGE_CANDIDATE)
        self.assert_waits(ctl, second, f"waiting:migration_unmerged:schema:public:{first.id}")
        with mock.patch.object(lanes, "_is_ancestor", side_effect=git.GitError("unreadable")):
            self.assert_waits(ctl, second, f"waiting:migration_ancestry_error:{first.id}")

        self.merge(first)
        self.assertEqual(ctl.step(second.id), State.BLOCKED)  # pinned before the merge
        self.assert_state(second, State.BLOCKED, f"migration_base_stale:{first.id}")
        dc.requeue(second.id, "operator:owner")
        self.assertEqual(ctl.step(second.id), State.BLOCKED)  # a requeue keeps the old pin

        fresh = self.submit("R9-003", [IDENTITY_MIGRATIONS])
        self.lease(ctl, fresh)
        self.assertEqual(ctl.step(fresh.id), State.WORKSPACE_READY)
        fresh.refresh_from_db()
        migration = Path(fresh.workspace_path) / IDENTITY_MIGRATIONS.replace("*", "0099_fixture.py")
        migration.parent.mkdir(parents=True)
        migration.write_text("# fixture\n")
        self.assertEqual(ctl.run_until_settled(fresh.id, timeout=60), State.MERGE_CANDIDATE)

    def _commit_human_migration(self) -> None:
        path = self.repo / "shop/migrations/0009_owner.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# owner migration\n")
        git.run(self.repo, "add", "--all")
        git.run(self.repo, "commit", "-q", "-m", "human migration", env=FIXTURE_ENV)

    def test_human_migration_after_pin_blocks_lane_claim(self) -> None:
        run = self.submit("R9-001", [IDENTITY_MIGRATIONS])
        self._commit_human_migration()
        ctl = dc.Controller(self.config)
        self.assertEqual(ctl.step(run.id), State.READY)
        self.assertEqual(ctl.step(run.id), State.BLOCKED)
        self.assert_state(run, State.BLOCKED, "migration_base_stale")
        self.assertFalse(TaskLease.objects.filter(run=run).exists())

    def test_human_migration_during_worker_is_checked_before_candidate(self) -> None:
        run = self.submit("R9-001", [IDENTITY_MIGRATIONS])
        ctl = dc.Controller(self.config)
        self.lease(ctl, run)
        for state in (
            State.WORKSPACE_READY,
            State.WORKER_RUNNING,
            State.VERIFYING,
            State.REVIEWING,
            State.INTEGRATING,
        ):
            run.refresh_from_db()
            ctl._move(run, state)
        self._commit_human_migration()
        with (
            mock.patch.object(ctl, "_paths", return_value=(self.repo, self.repo, self.repo)),
            mock.patch.object(git, "commit_candidate") as commit_candidate,
        ):
            self.assertEqual(ctl.step(run.id), State.CONFLICT)
        commit_candidate.assert_not_called()
        self.assert_state(run, State.CONFLICT, "migration_base_stale")
        self.assertFalse(TaskLease.objects.filter(run=run, released_at__isnull=True).exists())

    def test_integration_git_failure_moves_to_conflict_and_releases_lease(self) -> None:
        run = self.submit("R9-001", [IDENTITY_MIGRATIONS])
        ctl = dc.Controller(self.config)
        self.lease(ctl, run)
        for state in (
            State.WORKSPACE_READY,
            State.WORKER_RUNNING,
            State.VERIFYING,
            State.REVIEWING,
            State.INTEGRATING,
        ):
            run.refresh_from_db()
            ctl._move(run, state)
        unreadable = lanes.LaneConflict("waiting:migration_base_check_failed")
        with mock.patch.object(lanes, "check_migration_base", side_effect=unreadable):
            self.assertEqual(ctl.run_until_settled(run.id, timeout=5), State.CONFLICT)
        self.assert_state(run, State.CONFLICT, "waiting:migration_base_check_failed")
        self.assertFalse(TaskLease.objects.filter(run=run, released_at__isnull=True).exists())

    def test_chained_migration_symlink_fails_closed(self) -> None:
        (self.repo / "shop/schema").mkdir(parents=True, exist_ok=True)
        (self.repo / "shop/schema/0001_init.py").write_text("# init\n")
        (self.repo / "shop/link").symlink_to("schema")
        (self.repo / "shop/migrations").symlink_to("link")
        git.run(self.repo, "add", "--all")
        git.run(self.repo, "commit", "-q", "-m", "chained symlinked migrations", env=FIXTURE_ENV)
        head = git.rev_parse(self.repo, "main")
        with self.assertRaises(git.GitError):
            lanes.discover_migration_globs(self.repo, head)

    def test_preexisting_symlink_migration_dir_claims_lane_and_blocks_external_edit(self) -> None:
        (self.repo / "shop/schema").mkdir(parents=True, exist_ok=True)
        (self.repo / "shop/schema/0001_init.py").write_text("# init\n")
        (self.repo / "shop/migrations").symlink_to("schema")
        git.run(self.repo, "add", "--all")
        git.run(self.repo, "commit", "-q", "-m", "symlinked migrations", env=FIXTURE_ENV)
        head = git.rev_parse(self.repo, "main")
        globs = lanes.discover_migration_globs(self.repo, head)
        self.assertIn("shop/schema/*", globs)
        self.assertEqual(
            lanes.migration_lanes(["shop/schema/*"], migration_globs=globs), frozenset({lanes.SCHEMA_LANE})
        )
        # A run that did NOT claim the lane still gets caught if it edits through the symlink target.
        self.assertEqual(
            lanes.undeclared_migration_files(["shop/schema/0002.py"], ["docs/*"], repo=self.repo, commit=head),
            ["shop/schema/0002.py"],
        )
        # External commit modifying shop/schema/0002.py makes a pinned migration run stale.
        run = self.submit("R9-001", ["shop/schema/*"])
        (self.repo / "shop/schema/0002.py").write_text("# external\n")
        git.run(self.repo, "add", "--all")
        git.run(self.repo, "commit", "-q", "-m", "external schema edit", env=FIXTURE_ENV)
        ctl = dc.Controller(self.config)
        self.assertEqual(ctl.step(run.id), State.READY)
        self.assertEqual(ctl.step(run.id), State.BLOCKED)
        self.assert_state(run, State.BLOCKED, "migration_base_stale")

    def test_recovered_ready_workspace_keeps_lane_oldest_first_and_blocks_older_fresh_run(self) -> None:
        older_fresh, newer_recovered = self.pair([IDENTITY_MIGRATIONS], [CORE_MIGRATIONS])
        DevelopmentRun.objects.filter(id=older_fresh.id).update(state=State.READY, workspace_path="")
        DevelopmentRun.objects.filter(id=newer_recovered.id).update(state=State.READY, workspace_path="newer-workspace")
        ctl = dc.Controller(self.config)
        # An older fresh READY run with NO workspace must NOT steal the lane from a newer recovered workspace.
        with self.assertRaises(lanes.LaneConflict) as caught:
            ctl.acquire_lease(older_fresh)
        self.assertEqual(caught.exception.reason, f"waiting:migration_lane:schema:public:{newer_recovered.id}")
        # When BOTH READY runs have workspaces, the older one wins deterministically.
        DevelopmentRun.objects.filter(id=older_fresh.id).update(workspace_path="older-workspace")
        with self.assertRaises(lanes.LaneConflict) as caught:
            ctl.acquire_lease(newer_recovered)
        self.assertEqual(caught.exception.reason, f"waiting:migration_lane:schema:public:{older_fresh.id}")
        ctl.acquire_lease(older_fresh)

    def test_leased_state_without_lease_row_still_holds_lane(self) -> None:
        first, second = self.pair([CORE_MIGRATIONS], [IDENTITY_MIGRATIONS])
        ctl = dc.Controller(self.config)
        self.assertEqual(ctl.step(first.id), State.READY)
        self.assertEqual(ctl.step(first.id), State.LEASED)
        for state in (State.WORKSPACE_READY, State.WORKER_RUNNING, State.VERIFYING):
            first.refresh_from_db()
            ctl._move(first, state)
        TaskLease.objects.using(OWNER).filter(run=first).delete()
        with self.assertRaises(lanes.LaneConflict) as caught:
            ctl.acquire_lease(second)
        self.assertEqual(caught.exception.reason, f"waiting:migration_lane:schema:public:{first.id}")

    def test_paused_migration_run_keeps_the_lane(self) -> None:
        first, second = self.pair(["calc.py", CORE_MIGRATIONS], [IDENTITY_MIGRATIONS])
        limited = dc.Controller(self.scenario("rate_limit"))
        self.assertEqual(limited.run_until_settled(first.id, timeout=60), State.BUDGET_EXHAUSTED)
        ctl = dc.Controller(self.config)
        self.assert_waits(ctl, second, f"waiting:migration_lane:schema:public:{first.id}")
        dc.request_cancel(first.id, "operator:owner")
        self.assertEqual(ctl.step(first.id), State.CANCELLED)
        self.assertEqual(ctl.step(second.id), State.LEASED)

    def test_rerun_of_a_task_is_not_blocked_by_its_own_unmerged_candidate(self) -> None:
        paths = ["calc.py", CORE_MIGRATIONS]
        first, rerun, late = (self.submit("R9-001", paths) for _ in range(3))
        ctl = dc.Controller(self.config)
        self.assertEqual(ctl.run_until_settled(first.id, timeout=60), State.MERGE_CANDIDATE)
        self.lease(ctl, rerun)
        dc.request_cancel(rerun.id, "operator:owner")
        self.assertEqual(ctl.step(rerun.id), State.CANCELLED)
        self.merge(first)
        self.assertEqual([ctl.step(late.id), ctl.step(late.id)], [State.READY, State.BLOCKED])
        self.assert_state(late, State.BLOCKED, f"migration_base_stale:{first.id}")

    def test_undeclared_migration_fails_review(self) -> None:
        ctl = dc.Controller(self.config)
        sneaked = "shop/migrations/0001.py"

        def settle() -> DevelopmentRun:
            run = self.submit("R9-001", ["calc.py", "shop/*"])
            self.lease(ctl, run)
            self.assertEqual(ctl.step(run.id), State.WORKSPACE_READY)
            run.refresh_from_db()
            path = Path(run.workspace_path) / sneaked
            path.parent.mkdir(parents=True)
            path.write_text("# fixture\n")
            ctl.run_until_settled(run.id, timeout=60)
            return run

        self.assert_state(settle(), State.REVIEW_FAILED, f"undeclared_migration:{sneaked}")
        unreadable = lanes.LaneConflict("waiting:migration_discovery_failed")
        with mock.patch.object(lanes, "undeclared_migration_files", side_effect=unreadable):
            self.assert_state(settle(), State.REVIEW_FAILED, "undeclared_migration_discovery_failed")

    def test_unreadable_migration_directories_block_the_lease(self) -> None:
        run = self.submit("R9-001", [DEVCTL])
        ctl = dc.Controller(self.config)
        with mock.patch.object(lanes, "discover_migration_globs", side_effect=git.GitError("unreadable")):
            self.assert_waits(ctl, run, "waiting:migration_discovery_failed")
        self.assertEqual(ctl.step(run.id), State.LEASED)

    def test_the_stored_paths_decide(self) -> None:
        first, second = self.pair([CORE_MIGRATIONS], [IDENTITY_MIGRATIONS])
        ctl = dc.Controller(self.config)
        self.lease(ctl, first)
        second.allowed_paths = ["docs/readme.md"]
        with self.assertRaises(lanes.LaneConflict) as caught:
            ctl.acquire_lease(second)
        self.assertEqual(caught.exception.reason, f"waiting:migration_lane:schema:public:{first.id}")

    def test_becoming_ready_never_releases_another_controllers_lease(self) -> None:
        run = self.submit("R9-001", [DEVCTL])
        a, b = dc.Controller(self.config), dc.Controller(self.config)
        lease = b.acquire_lease(run)
        self.assertEqual(a.step(run.id), State.READY)
        lease.refresh_from_db()
        self.assertEqual((lease.holder, lease.released_at), (b.holder, None))

    def test_losing_the_state_race_leaves_the_winner_alone(self) -> None:
        run = self.submit("R9-001", [DEVCTL])
        a, b = dc.Controller(self.config), dc.Controller(self.config)
        self.assertEqual(a.step(run.id), State.READY)
        stale = DevelopmentRun.objects.get(id=run.id)
        self.assertEqual(b.step(run.id), State.LEASED)
        a._lease(stale)  # the task's lease is taken; the waiting reason must not reach the leased run
        self.assert_state(run, State.LEASED, "")
        self.assertEqual(TaskLease.objects.get(run=run, released_at__isnull=True).holder, b.holder)

    def test_losing_the_state_race_rolls_the_lease_back(self) -> None:
        run = self.submit("R9-001", [DEVCTL])
        ctl = dc.Controller(self.config)
        self.assertEqual(ctl.step(run.id), State.READY)
        stale = DevelopmentRun.objects.get(id=run.id)
        dc.request_cancel(run.id, "operator:owner")  # moves the version on
        with self.assertRaises(dc.StaleRun):
            ctl._lease(stale)
        self.assertFalse(TaskLease.objects.filter(run=run).exists())  # never committed, not merely released

    def test_concurrent_step_calls_on_same_run_admit_one_controller(self) -> None:
        run = self.submit("R9-001", [DEVCTL])
        self.assertEqual(dc.Controller(self.config).step(run.id), State.READY)
        barrier = threading.Barrier(2)

        def step_once(holder: str) -> str:
            try:
                barrier.wait(timeout=5)
                return dc.Controller(self.config, holder=holder).step(run.id)
            except dc.StaleRun:
                return "stale"
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(step_once, "ctl-1")
            f2 = pool.submit(step_once, "ctl-2")
            results = [f1.result(timeout=10), f2.result(timeout=10)]
        self.assertIn(State.LEASED, results)
        self.assertEqual(TaskLease.objects.filter(run=run, released_at__isnull=True).count(), 1)
        self.assert_state(run, State.LEASED, "")

    def test_ref_spelling_alias_cannot_bypass_migration_ownership(self) -> None:
        first = dc.submit(
            self.config,
            task_id="R9-001",
            execution_profile_id=PRIME,
            gate_policy_id="fixture",
            started_by="operator:owner",
            allowed_paths=[CORE_MIGRATIONS, "calc.py"],
            base_ref="main",
        )
        second = dc.submit(
            self.config,
            task_id="R9-003",
            execution_profile_id=PRIME,
            gate_policy_id="fixture",
            started_by="operator:owner",
            allowed_paths=[IDENTITY_MIGRATIONS, "calc.py"],
            base_ref="refs/heads/main",
        )
        ctl = dc.Controller(self.config)
        self.assertEqual(ctl.run_until_settled(first.id), State.MERGE_CANDIDATE)
        self.assertEqual(ctl.step(second.id), State.READY)
        self.assert_waits(ctl, second, f"waiting:migration_unmerged:schema:public:{first.id}")

    def test_stale_blocked_run_does_not_deadlock_fresh_migration_run(self) -> None:
        first, stale = self.pair([CORE_MIGRATIONS, "calc.py"], [IDENTITY_MIGRATIONS, "calc.py"])
        ctl = dc.Controller(self.config)
        self.assertEqual(ctl.run_until_settled(first.id), State.MERGE_CANDIDATE)
        self.merge(first)
        DevelopmentRun.objects.filter(id=stale.id).update(workspace_path="stale-migration-workspace")
        self.assertEqual(ctl.step(stale.id), State.READY)
        self.assertEqual(ctl.step(stale.id), State.BLOCKED)
        self.assert_state(stale, State.BLOCKED, f"migration_base_stale:{first.id}")
        # An unrelated task's fresh migration run on the updated base must NOT be deadlocked by the stale BLOCKED run.
        spec = self.repo / "specs/R9/R9-004-fresh.md"
        spec.write_text("# R9-004\n\n## Depends on\n- nothing\n\n## Goal\nFresh migration.\n")
        git.run(self.repo, "add", "--all")
        git.run(self.repo, "commit", "-q", "-m", "fresh task", env=FIXTURE_ENV)
        fresh = self.submit("R9-004", [IDENTITY_MIGRATIONS, "calc.py"])
        self.lease(ctl, fresh)
        self.assert_state(fresh, State.LEASED, "")

    def test_disjoint_runs_lease_concurrently(self) -> None:
        first, second = self.pair([DEVCTL], [AI])
        ctl = dc.Controller(self.config)
        self.lease(ctl, first)
        self.lease(ctl, second)
        self.assertEqual(TaskLease.objects.filter(run__in=[first, second], released_at__isnull=True).count(), 2)

    def test_expired_lease_blocks_until_released(self) -> None:
        first, second = self.pair([DEVCTL], [DEVCTL])
        ctl = dc.Controller(self.config)
        self.lease(ctl, first)
        TaskLease.objects.using(OWNER).filter(run_id=first.id).update(expires_at=timezone.now() - timedelta(hours=1))
        self.assert_waits(ctl, second, f"waiting:path_overlap:{first.id}")
        ctl.recover_orphaned_run(first.id)
        self.assertEqual(ctl.step(second.id), State.LEASED)

    def test_lock_needs_a_transaction(self) -> None:
        run, _ = self.pair([DEVCTL], [AI])
        with self.assertRaises(transaction.TransactionManagementError):
            lanes.check_and_lock_lanes(run)

    def test_a_second_attempt_blocks_until_the_first_commits(self) -> None:
        first, second = self.pair([CORE_MIGRATIONS], [IDENTITY_MIGRATIONS])
        t1_locked, release_t1, t2_done = threading.Event(), threading.Event(), threading.Event()

        def hold() -> None:
            try:
                with transaction.atomic():  # keeps the advisory lock until release_t1
                    dc.Controller(self.config).acquire_lease(first)
                    t1_locked.set()
                    release_t1.wait(30)
            finally:
                connections.close_all()

        def attempt() -> str:
            try:
                dc.Controller(self.config).acquire_lease(second)
                return "leased"
            except lanes.LaneConflict as conflict:
                return conflict.reason
            finally:
                t2_done.set()
                connections.close_all()

        def lock_waiters() -> int:
            with connections["default"].cursor() as cursor:
                cursor.execute(
                    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
                    " AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
                )
                return int(cursor.fetchone()[0])

        with ThreadPoolExecutor(2) as pool:
            try:
                t1 = pool.submit(hold)
                self.assertTrue(t1_locked.wait(10))
                t2 = pool.submit(attempt)
                deadline = time.monotonic() + 10
                while not lock_waiters() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertEqual(lock_waiters(), 1)
                self.assertFalse(t2_done.wait(0.25))
            finally:
                release_t1.set()
            t1.result(timeout=10)
            self.assertEqual(t2.result(timeout=10), f"waiting:migration_lane:schema:public:{first.id}")

    def race(self, first: Sequence[str], second: Sequence[str], reason: str) -> None:
        runs = self.pair(first, second)
        barrier = threading.Barrier(2)
        check = lanes.find_lease_conflict

        def slow_check(*args: Any, **kwargs: Any) -> str | None:
            found = check(*args, **kwargs)
            time.sleep(0.5)  # holds the check-to-insert window open: without the lock, both runs would get a lease
            return found

        def attempt(run: DevelopmentRun) -> str:
            try:
                barrier.wait(timeout=10)
                dc.Controller(self.config).acquire_lease(run)
                return "leased"
            except lanes.LaneConflict as conflict:
                return conflict.reason
            finally:
                connections.close_all()

        with mock.patch.object(lanes, "find_lease_conflict", slow_check), ThreadPoolExecutor(2) as pool:
            results = list(pool.map(attempt, runs))
        winner = TaskLease.objects.get(run__in=runs, released_at__isnull=True).run_id  # exactly one
        self.assertCountEqual(results, ["leased", f"{reason}:{winner}"])

    def test_race_for_a_migration_lane_admits_one(self) -> None:
        self.race([CORE_MIGRATIONS], [IDENTITY_MIGRATIONS], "waiting:migration_lane:schema:public")

    def test_race_for_overlapping_paths_admits_one(self) -> None:
        self.race([DEVCTL], ["apps/core/presence_core/devctl/git.py"], "waiting:path_overlap")
