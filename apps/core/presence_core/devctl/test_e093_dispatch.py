"""E-093 regression tests for console mutations and controller-to-worker dispatch."""

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlencode, urlparse

import jwt
from allauth.socialaccount.models import SocialAccount
from django.conf import settings
from django.contrib.auth.signals import user_logged_in
from django.contrib.sessions.backends.db import SessionStore
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.core.management import call_command
from django.db import connections, transaction
from django.db.models import QuerySet
from django.http import HttpRequest, HttpResponse
from django.test import Client, RequestFactory, SimpleTestCase, TransactionTestCase, override_settings, tag
from django.utils import timezone
from django.utils.crypto import salted_hmac

from presence_core.devctl import adapters, controller, dispatch, git, step_up, views
from presence_core.devctl.contracts import Limits, RunSpec
from presence_core.devctl.models import DevelopmentRun
from presence_core.identity.adapter import InvitationOnlyAdapter
from presence_core.identity.models import Person
from presence_core.identity.tests import CLIENT_ID, PROVIDERS, _FakeGoogle

NOW = 1_800_000_000
RUN = uuid.UUID("aaaaaaaa-bbbb-cccc-dddd-000000000001")
SUBMIT: dict[str, Any] = {"task_id": "R0-011", "execution_profile_id": "p1", "allowed_paths": ["src/*"]}
AUTH = step_up.AUTH_TIME_SESSION_KEY
PENDING = step_up.STEP_UP_PENDING_SESSION_KEY
GRANT = step_up.STEP_UP_GRANT_SESSION_KEY
TARGET = "devctl:task:R0-011"
DIGEST = step_up.action_contract_sha256("submit", **SUBMIT)
CONFIRM = step_up.expected_confirmation("submit", **SUBMIT)
ROOT = "/api/dev/runs"


def google_signin(challenge: str | None, **claims: Any) -> Mock:
    """What allauth passes on after a Google callback whose OAuth state was started for `challenge`."""
    state = {} if challenge is None else {"next": step_up.CHALLENGE_NEXT_PREFIX + challenge}
    return Mock(account=Mock(provider="google", extra_data=claims), state=state)


@contextmanager
def manual_transaction() -> Iterator[None]:
    """A caller that turned autocommit off by hand, which transaction.atomic(durable=True) does not notice."""
    transaction.set_autocommit(False)
    try:
        yield
    finally:
        transaction.rollback()
        transaction.set_autocommit(True)


def tombstone_key(grant_id: str) -> str:
    return "used" + salted_hmac("presence.devctl.step_up.tombstone", grant_id, algorithm="sha256").hexdigest()[:36]


class GoogleLoginTestCase(TransactionTestCase):
    def google_start(self, client: Client, url: str = "/accounts/google/login/") -> dict[str, list[str]]:
        """Start a login through the real allauth view. Return the query sent to Google."""
        start = client.post(url, {"process": "login"})
        self.assertEqual(start.status_code, 302)
        self.assertTrue(start["Location"].startswith("https://accounts.google.com/"))
        return parse_qs(urlparse(start["Location"]).query)

    def google_finish(self, client: Client, state: str, params: dict[str, str] | None = None, **claims: Any) -> Any:
        """Return the response of the real allauth callback for the login that `state` belongs to."""
        now = int(time.time())
        token = {
            "iss": "https://accounts.google.com",
            "aud": CLIENT_ID,
            "iat": now,
            "exp": now + 300,
            "sub": "sub-operator",
            "email": "operator@example.com",
            "email_verified": True,
            **claims,
        }
        fake = _FakeGoogle(jwt.encode(token, secrets.token_bytes(32), algorithm="HS256"))
        with patch.object(InvitationOnlyAdapter, "get_requests_session", return_value=fake):
            response = client.get(
                "/accounts/google/login/callback/", {"code": "test-code", "state": state, **(params or {})}
            )
        self.assertTrue(fake.urls)
        return response

    def google_callback(
        self, client: Client, url: str = "/accounts/google/login/", **claims: Any
    ) -> tuple[dict[str, list[str]], Any]:
        query = self.google_start(client, url)
        return query, self.google_finish(client, query["state"][0], **claims)


class FreshnessTests(SimpleTestCase):
    def setUp(self) -> None:
        self.request = HttpRequest()
        self.audit = self.enterContext(patch.object(step_up, "record_step_up_audit"))
        self.enterContext(self.settings(PRESENCE_STEP_UP_MAX_AGE_SECONDS=120))

    def test_login_stamps_session_only_when_available(self) -> None:
        step_up.record_auth_time(None, None, None)
        step_up.record_auth_time(None, self.request, None)
        self.request.session = SessionStore()
        with patch.object(time, "time", return_value=NOW + 0.9):
            step_up.record_auth_time(None, self.request, None)
        self.assertEqual(self.request.session["presence_auth_time"], NOW)

    def begin(self, now: int = NOW) -> str:
        return step_up.begin_step_up(
            self.request, user_id=1, action="submit", target=TARGET, contract_sha256=DIGEST, now=now
        )

    def issue(self, **changes: Any) -> None:
        self.request.session = SessionStore()
        challenge = self.begin()
        self.assertNotIn(GRANT, self.request.session)
        self.request.session[PENDING][challenge].update(changes)
        with patch.object(time, "time", return_value=NOW):
            step_up.record_auth_time(
                None, self.request, Mock(pk=1), sociallogin=google_signin(challenge, auth_time=NOW)
            )
        self.assertNotIn(PENDING, self.request.session)

    def check(self) -> dict[str, Any]:
        return step_up.check_step_up_present(
            self.request, actor="operator:test", user_id=1, action="submit", target="devctl:submit", now=NOW
        )

    def assert_denied(self, decision: str) -> None:
        self.audit.reset_mock()
        with self.assertRaisesRegex(step_up.StepUpError, "step_up_required"):
            self.check()
        self.audit.assert_called_once_with(
            actor="operator:test", action="submit", target="devctl:submit", result="denied", decision=decision
        )

    def test_only_recent_matching_intents_promoted_and_login_clears_grant(self) -> None:
        self.assert_denied("grant_missing")
        for changes in (
            {"created_at": True},
            {"created_at": NOW - 121},
            {"created_at": NOW + 31},
            {"created_at": None},
            {"user_id": "2"},
            {"action": "read"},
            {"target": " "},
            {"contract_sha256": "F" * 64},
        ):
            with self.subTest(changes=changes):
                self.audit.reset_mock()
                self.issue(**changes)
                expected = "expired_challenge" if "created_at" in changes else "invalid_intent"
                self.assertEqual([c.kwargs["decision"] for c in self.audit.call_args_list], [expected])
                self.assert_denied("grant_missing")
        for created in (NOW - 120, NOW + 30):
            self.issue(created_at=created)
            self.assertEqual(self.check()["expires_at"], NOW + 120)
            step_up.record_auth_time(None, self.request, Mock(pk=1))
            self.assert_denied("grant_missing")

    def test_only_a_google_sign_in_creates_a_grant(self) -> None:
        other = google_signin(None, auth_time=NOW)
        other.account.provider = "github"
        for sociallogin in (None, Mock(account=None), other):
            with self.subTest(sociallogin=sociallogin):
                self.request.session = SessionStore()
                challenge = self.begin()
                if sociallogin is not None:
                    sociallogin.state = google_signin(challenge).state
                self.audit.reset_mock()
                with patch.object(time, "time", return_value=NOW):
                    step_up.record_auth_time(None, self.request, Mock(pk=1), sociallogin=sociallogin)
                self.assertNotIn(GRANT, self.request.session)
                self.assertNotIn(PENDING, self.request.session)
                self.audit.assert_called_once_with(
                    actor="operator:1",
                    action="submit",
                    result="denied",
                    target=TARGET,
                    decision="missing_oidc_evidence",
                    detail={"contract_sha256": DIGEST},
                    durable=False,
                )

    def test_pending_intents_are_bounded_and_expired_ones_pruned(self) -> None:
        self.request.session = SessionStore()
        self.request.session[PENDING] = {"user_id": "1", "created_at": NOW}  # the former single-intent format
        self.begin(now=NOW - 121)
        challenges = [self.begin() for _ in range(10)]
        self.assertEqual(len(set(challenges)), 10)
        self.assertEqual(list(self.request.session[PENDING]), challenges[-8:])

    def test_provider_login_needs_a_fresh_auth_time(self) -> None:
        def callback(extra_data: object) -> None:
            self.audit.reset_mock()
            self.request.session = SessionStore()
            sociallogin = google_signin(self.begin(now=NOW - 60))
            sociallogin.account.extra_data = extra_data
            with patch.object(time, "time", return_value=NOW):
                step_up.record_auth_time(None, self.request, Mock(pk=1), sociallogin=sociallogin)
            self.assertNotIn(PENDING, self.request.session)

        cases: tuple[tuple[object, str], ...] = (
            (None, "missing_oidc_auth_time"),
            ({}, "missing_oidc_auth_time"),
            ({"auth_time": None}, "missing_oidc_auth_time"),
            ({"auth_time": True}, "invalid_oidc_auth_time"),
            ({"auth_time": str(NOW)}, "invalid_oidc_auth_time"),
            ({"auth_time": float(NOW)}, "invalid_oidc_auth_time"),
            ({"auth_time": 0}, "invalid_oidc_auth_time"),
            ({"auth_time": -NOW}, "invalid_oidc_auth_time"),
            ({"auth_time": NOW - 91}, "stale_oidc_auth_time"),
            ({"auth_time": NOW + 31}, "future_oidc_auth_time"),
        )
        for extra_data, decision in cases:
            with self.subTest(extra_data=extra_data):
                callback(extra_data)
                self.assertNotIn(GRANT, self.request.session)
                self.audit.assert_called_once_with(
                    actor="operator:1",
                    action="submit",
                    result="denied",
                    target=TARGET,
                    decision=decision,
                    detail={"contract_sha256": DIGEST},
                    durable=False,
                )
        for auth_time in (NOW - 90, NOW, NOW + 30):
            callback({"auth_time": auth_time})
            self.assertEqual(self.check()["oidc_auth_time"], auth_time)
            self.audit.assert_not_called()

    def test_session_type_and_clock_boundaries(self) -> None:
        self.issue()
        valid = self.check()
        for changes in (
            {"grant_id": "bad"},
            {"grant_id": "F" * 32},
            {"grant_id": "a" * 33},
            {"issued_at": True},
            {"expires_at": float(NOW + 120)},
            {"issued_at": NOW + 31},
            {"expires_at": NOW + 121},
            {"issued_at": NOW - 1, "expires_at": NOW},
            {"issued_at": NOW + 1, "expires_at": NOW + 1},
            {"user_id": "2"},
            {"action": "resume"},
            {"oidc_provider": None},
            {"oidc_provider": "github"},
            {"oidc_auth_time": None},
            {"oidc_auth_time": True},
            {"oidc_auth_time": float(NOW)},
            {"oidc_auth_time": NOW - 151},
            {"oidc_auth_time": NOW + 31},
        ):
            with self.subTest(changes=changes):
                self.request.session[GRANT] = valid | changes
                self.assert_denied("grant_invalid")
        self.request.session[GRANT] = valid | {"issued_at": NOW + 30}
        self.assertEqual(self.check()["issued_at"], NOW + 30)

    def test_strict_max_age_and_precedence(self) -> None:
        self.request.session = SessionStore()
        self.request.session[AUTH] = NOW
        for bad in (0, -1, 301, "abc", True, 1.0, "", "1_0", " 1", "1.2", "9" * 5000):
            with self.subTest(value=bad), self.settings(PRESENCE_STEP_UP_MAX_AGE_SECONDS=bad):
                self.issue()
                self.assertNotIn(GRANT, self.request.session)
                self.assert_denied("step_up_misconfigured")
        name = "PRESENCE_STEP_UP_MAX_AGE_SECONDS"
        with patch.dict(os.environ, {name: "300"}), self.settings(PRESENCE_STEP_UP_MAX_AGE_SECONDS=None):
            self.assertEqual(step_up.max_age_seconds(), 300)
            with self.settings(PRESENCE_STEP_UP_MAX_AGE_SECONDS=1):
                self.assertEqual(step_up.max_age_seconds(), 1)
            os.environ[name] = "0"
            self.assert_denied("step_up_misconfigured")
            os.environ[name] = ""
            self.assertEqual(step_up.max_age_seconds(), 120)
            del os.environ[name]
            self.assertEqual(step_up.max_age_seconds(), 120)

    def test_confirmation_targets(self) -> None:
        contract: dict[str, Any] = {"action": "submit", **SUBMIT, "gate_policy_id": "r0-default"}
        digest = hashlib.sha256(json.dumps(contract, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.assertEqual(DIGEST, digest)
        self.assertEqual(CONFIRM, f"submit:R0-011:p1:{digest[:12]}")
        self.assertNotEqual(
            step_up.expected_confirmation("submit", task_id="a:b", execution_profile_id="c"),
            step_up.expected_confirmation("submit", task_id="a", execution_profile_id="b:c"),
        )
        for profile in (None, "p:2", "π"):
            contract = {"action": "resume", "run_id": str(RUN), "execution_profile_id": profile or ""}
            digest = hashlib.sha256(json.dumps(contract, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            self.assertEqual(
                step_up.expected_confirmation("resume", run_id=RUN.hex, execution_profile_id=profile),
                f"resume:{RUN}:{digest[:12]}",
            )
        self.assertEqual(step_up.expected_confirmation("cancel", run_id=str(RUN).upper()), f"cancel:{RUN}")
        for task, profile in (("", "p"), ("t", None), (None, "p"), ("t", " ")):
            with self.assertRaises(ValueError):
                step_up.expected_confirmation("submit", task_id=task, execution_profile_id=profile)


@override_settings(PRESENCE_STEP_UP_MAX_AGE_SECONDS=120)
class ConfirmationTests(SimpleTestCase):
    def setUp(self) -> None:
        self.factory = RequestFactory()
        self.operator = Person(is_operator=True)
        self.enterContext(patch.object(controller.Config, "from_settings"))
        self.enterContext(patch.object(controller, "run_report", return_value={}))
        self.mutations: dict[step_up.Action, Any] = {
            "submit": self.enterContext(patch.object(controller, "submit")),
            "cancel": self.enterContext(patch.object(controller, "request_cancel")),
            "resume": self.enterContext(patch.object(controller, "requeue")),
        }
        # Exercise the real audit event construction without opening a transaction in SimpleTestCase.
        self.enterContext(patch.object(step_up, "transaction"))
        self.append = self.enterContext(patch.object(step_up, "append_audit"))

    def post(
        self, action: step_up.Action, body: bytes, *, stale: bool = False, contract: dict[str, Any] | None = None
    ) -> HttpResponse:
        request = self.factory.post("/", body, content_type="application/json")
        request.user = self.operator
        request.session = SessionStore()
        fields = contract if contract is not None else (SUBMIT if action == "submit" else {})
        target = TARGET if action == "submit" else f"devctl:run:{RUN}"
        challenge = step_up.begin_step_up(
            request,
            user_id=self.operator.pk,
            action=action,
            target=target,
            contract_sha256=step_up.action_contract_sha256(action, run_id=RUN, **fields),
        )
        signin = google_signin(challenge, auth_time=int(time.time()))
        step_up.record_auth_time(None, request, self.operator, sociallogin=signin)
        if stale:
            for field in ("issued_at", "expires_at", "oidc_auth_time"):
                request.session[GRANT][field] -= 121
        if action == "submit":
            return views.submit(request)
        if action == "cancel":
            return views.cancel(request, RUN)
        return views.resume(request, RUN)

    def assert_error(self, response: HttpResponse, status: int, code: str) -> None:
        self.assertEqual(response.status_code, status)
        self.assertEqual(json.loads(response.content), {"error": code})
        for mutation in self.mutations.values():
            mutation.assert_not_called()

    def test_freshness_before_body_and_detail_exempt(self) -> None:
        for action in self.mutations:
            self.assert_error(self.post(action, b"{", stale=True), 403, "step_up_required")
            event = self.append.call_args.args[0]
            self.assertEqual(event.policy_decision, "grant_invalid")
            self.assertEqual(event.target, "devctl:submit" if action == "submit" else f"devctl:run:{RUN}")
        self.append.reset_mock()
        request = self.factory.get("/")
        request.user = self.operator
        request.session = SessionStore()
        request.session[AUTH] = 1
        with patch.object(DevelopmentRun.objects, "get"):
            self.assertEqual(views.detail(request, RUN).status_code, 200)
        self.append.assert_not_called()

    def test_cancel_body_and_empty_requests(self) -> None:
        for body in (b"{", b'{"unexpected":1}', b"null"):
            self.assert_error(self.post("cancel", body), 400, "invalid_request")
        self.append.assert_not_called()
        for action in ("cancel", "resume"):
            self.assert_error(self.post(action, b""), 403, "confirmation_required")
            self.assertEqual(self.append.call_args.args[0].policy_decision, "confirmation_missing")

    def test_each_consequence_requires_exact_confirmation(self) -> None:
        other = uuid.uuid4()
        cases: tuple[tuple[step_up.Action, dict[str, Any], str, tuple[str, ...]], ...] = (
            ("submit", SUBMIT, CONFIRM, ("submit:R0-012:p1", "submit:R0-011:p2", "resume:R0-011:p1")),
            ("cancel", {}, f"cancel:{RUN}", (f"resume:{RUN}", f"cancel:{other}")),
            (
                "resume",
                {},
                step_up.expected_confirmation("resume", run_id=RUN),
                (f"resume:{RUN}:p2", f"resume:{other}", f"cancel:{RUN}"),
            ),
            (
                "resume",
                {"execution_profile_id": "p2"},
                step_up.expected_confirmation("resume", run_id=RUN, execution_profile_id="p2"),
                (f"resume:{RUN}", f"resume:{RUN}:p1"),
            ),
        )
        for action, payload, expected, mismatches in cases:
            with self.subTest(expected=expected):
                self.append.reset_mock()
                invalid: object
                for invalid in (None, 4, False, [], {}, " ", "bad\x00", "\ud800"):
                    raw = json.dumps(payload | {"confirm": invalid}).encode()
                    self.assert_error(self.post(action, raw, contract=payload), 400, "invalid_request")
                self.append.assert_not_called()
                self.assert_error(
                    self.post(action, json.dumps(payload).encode(), contract=payload), 403, "confirmation_required"
                )
                self.assertEqual(self.append.call_args.args[0].policy_decision, "confirmation_missing")
                for wrong in (*mismatches, "private-π"):
                    raw = json.dumps(payload | {"confirm": wrong}).encode()
                    self.assert_error(self.post(action, raw, contract=payload), 403, "confirmation_required")
                    event = self.append.call_args.args[0]
                    self.assertEqual((event.result, event.policy_decision), ("denied", "confirmation_mismatch"))
                    self.assertNotIn(wrong, str(event.detail))
                raw = json.dumps(payload | {"confirm": expected}).encode()
                self.assertEqual(self.post(action, raw, contract=payload).status_code, 200)
                event = self.append.call_args.args[0]
                self.assertEqual((event.result, event.policy_decision), ("success", "step_up_verified"))
                self.assertEqual(
                    set(event.detail),
                    {
                        "contract_sha256",
                        "grant_id",
                        "oidc_auth_time",
                        "gate_policy_id",
                        "allowed_paths",
                        "execution_profile_id",
                        "control_action",
                    },
                )
                self.assertEqual(
                    event.detail["contract_sha256"], step_up.action_contract_sha256(action, run_id=RUN, **payload)
                )
                self.assertRegex(event.detail["grant_id"], r"^[0-9a-f]{32}$")
                self.assertEqual(event.detail["control_action"], action)
                self.mutations[action].assert_called_once()
                self.mutations[action].reset_mock()

    @override_settings(PRESENCE_DEVCTL={"gate_policies": {"r0-default": {}, "other": {}}})
    def test_contract_changes_fail_even_with_new_confirmation(self) -> None:
        for changes in (
            {"allowed_paths": ["src/*", "docs/*"]},
            {"gate_policy_id": "other"},
            {"execution_profile_id": "p2"},
            {"task_id": "R0-012"},
        ):
            fields = SUBMIT | changes
            raw = json.dumps(fields | {"confirm": step_up.expected_confirmation("submit", **fields)}).encode()
            self.assert_error(self.post("submit", raw), 403, "step_up_required")
            self.assertEqual(self.append.call_args.args[0].policy_decision, "grant_mismatch")

    def test_input_limits_before_audit(self) -> None:
        self.assert_error(self.post("submit", b"x" * 16385, stale=True), 400, "invalid_request")
        for field in ("task_id", "execution_profile_id", "gate_policy_id", "allowed_paths", "confirm"):
            limit = {"confirm": 300, "allowed_paths": 256}.get(field, 100)
            for value in ("x" * (limit + 1), "a\tb", "a\rb", "a\nb", "a\x7fb", "a\u200bb"):
                raw = json.dumps(SUBMIT | {field: [value] if field == "allowed_paths" else value}).encode()
                self.assert_error(self.post("submit", raw), 400, "invalid_request")
        self.append.assert_not_called()

    def test_normal_login_denies_before_parsing_or_auditing_supplied_target(self) -> None:
        request = self.factory.post("/", {"task_id": "untrusted"}, content_type="application/json")
        request.user = self.operator
        request.session = SessionStore()
        step_up.record_auth_time(None, request, self.operator)
        self.assert_error(views.submit(request), 403, "step_up_required")
        event = self.append.call_args.args[0]
        self.assertEqual(event.target, "devctl:submit")
        self.assertNotIn("untrusted", str(event))

    def test_persisted_grant_must_still_match_when_locked(self) -> None:
        request = self.factory.post("/", SUBMIT | {"confirm": CONFIRM}, content_type="application/json")
        request.user = self.operator
        session = request.session = SessionStore()
        challenge = step_up.begin_step_up(
            request, user_id=self.operator.pk, action="submit", target=TARGET, contract_sha256=DIGEST
        )
        signin = google_signin(challenge, auth_time=int(time.time()))
        step_up.record_auth_time(None, request, self.operator, sociallogin=signin)
        grant = session[GRANT]
        session._session_key = "s" * 32
        row = Mock(expire_date=timezone.now() + timedelta(hours=1))
        with (
            patch.object(Session.objects, "select_for_update") as lock,
            patch.object(Session.objects, "get_or_create", side_effect=[(Mock(), True), (Mock(), False)]) as claim,
        ):
            first = lock.return_value.filter.return_value.first
            stored: dict[str, Any] | None
            for stored in (
                None,
                {},
                grant | {"grant_id": "0" * 32},
                grant | {"user_id": "other"},
                grant | {"target": "other"},
                grant | {"action": "cancel"},
                grant | {"contract_sha256": "f" * 64},
                grant | {"expires_at": 1},
                grant | {"oidc_provider": None},
                {k: v for k, v in grant.items() if k != "oidc_auth_time"},
            ):
                session[GRANT] = grant
                first.return_value = None if stored is None else row
                row.session_data = session.encode({GRANT: stored} if stored else {})
                self.assert_error(views.submit(request), 403, "step_up_required")
                self.assertNotIn(GRANT, session)
                self.assertEqual(
                    self.append.call_args.args[0].policy_decision,
                    "session_not_found" if stored is None else "grant_already_consumed",
                )
            row.save.assert_not_called()
            claim.assert_not_called()
            session[GRANT] = grant
            stale = row.session_data = session.encode({GRANT: grant, "other": "preserved"})
            self.assertEqual(views.submit(request).status_code, 200)
            self.assertNotIn(GRANT, session)
            row.save.assert_called_once_with(update_fields=["session_data"])
            self.assertEqual(session.decode(row.session_data), {"other": "preserved"})
            self.assertEqual(self.append.call_args.args[0].policy_decision, "step_up_verified")

            claim.assert_called_once_with(
                session_key=tombstone_key(grant["grant_id"]),
                defaults={"session_data": "", "expire_date": row.expire_date},
            )
            row.session_data = stale
            session[GRANT] = grant
            replay = views.submit(request)
            self.assertEqual((replay.status_code, json.loads(replay.content)), (403, {"error": "step_up_required"}))
            self.assertEqual(self.append.call_args.args[0].policy_decision, "grant_already_consumed")
            self.mutations["submit"].assert_called_once()

    def test_tombstone_decodes_to_an_empty_session(self) -> None:
        with self.assertLogs("django.security.SuspiciousSession", level="WARNING"):
            self.assertEqual(SessionStore().decode(""), {})

    def test_audit_failure_blocks_all_mutations(self) -> None:
        self.append.side_effect = RuntimeError("audit failed")
        cases: tuple[tuple[step_up.Action, dict[str, Any]], ...] = (
            ("submit", SUBMIT | {"confirm": CONFIRM}),
            ("cancel", {"confirm": f"cancel:{RUN}"}),
            ("resume", {"confirm": step_up.expected_confirmation("resume", run_id=RUN)}),
        )
        for action, payload in cases:
            with self.subTest(action=action), self.assertRaisesRegex(RuntimeError, "audit failed"):
                self.post(action, json.dumps(payload).encode())
        for mutation in self.mutations.values():
            mutation.assert_not_called()

    def test_audit_discards_accidental_confirmation_metadata(self) -> None:
        step_up.record_step_up_audit(
            actor="operator:test",
            action="submit",
            result="denied",
            target="devctl:submit",
            decision="confirmation_mismatch",
            detail={"confirm": "private-value", "auth_age_seconds": 2, "control_action": "cancel"},
        )
        self.assertEqual(self.append.call_args.args[0].detail, {"control_action": "submit", "auth_age_seconds": 2})


@tag("integration")
@override_settings(PRESENCE_STEP_UP_MAX_AGE_SECONDS=120, SOCIALACCOUNT_PROVIDERS=PROVIDERS)
class StepUpLedgerTests(GoogleLoginTestCase):
    databases = {"default", "migrator"}

    def setUp(self) -> None:
        cache.clear()  # rate-limit counters
        self.addCleanup(cache.clear)
        self.operator = Person(is_operator=True)
        self.operator.set_unusable_password()
        self.operator.save()
        SocialAccount.objects.create(user=self.operator, provider="google", uid="sub-operator")
        self.client.force_login(self.operator)
        self.enterContext(patch.object(controller.Config, "from_settings"))
        self.enterContext(patch.object(controller, "run_report", return_value={}))

    def tearDown(self) -> None:
        with transaction.atomic(using="migrator"), connections["migrator"].cursor() as cursor:
            cursor.execute("ALTER TABLE audit.platform_event DISABLE TRIGGER USER")
            cursor.execute("TRUNCATE audit.platform_event")
            cursor.execute("ALTER TABLE audit.platform_event ENABLE TRIGGER USER")
        Session.objects.all().delete()
        super().tearDown()

    @classmethod
    def tearDownClass(cls) -> None:
        connections["default"].close()
        super().tearDownClass()

    def begin(self, action: step_up.Action = "submit", payload: dict[str, Any] | None = None) -> str:
        fields = dict(payload if payload is not None else SUBMIT)
        if action != "submit":
            fields["run_id"] = str(RUN)
        response = self.client.post(f"{ROOT}/step-up", {"action": action, **fields}, content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.reauth_url: str = response.json()["reauth_url"]
        self.challenge = list(self.client.session[PENDING])[-1]
        self.assertEqual(self.reauth_url, step_up.reauth_url(self.challenge))
        self.assertNotIn(GRANT, self.client.session)
        confirm: str = response.json()["confirm"]
        return confirm

    def google_login(self, url: str = "/accounts/google/login/", **extra_claims: Any) -> dict[str, list[str]]:
        """Sign in through the real allauth views and return the query sent to Google."""
        query, response = self.google_callback(self.client, url, **extra_claims)
        self.assertEqual(response.status_code, 302)
        return query

    def reauthenticate(self) -> None:
        """Complete the Google step-up that begin() started."""
        self.google_login(self.reauth_url, auth_time=int(time.time()))
        self.assertIn(GRANT, self.client.session)

    def sign_in_with_google(self) -> None:
        self.client = Client()
        self.google_login()

    def decisions(self) -> list[str]:
        """Refused step-ups, read on a separate connection that sees only committed rows."""
        with connections["migrator"].cursor() as cursor:
            cursor.execute(
                """SELECT policy_decision FROM audit.platform_event
                   WHERE action = 'devctl.step_up' AND result = 'denied' ORDER BY occurred_at"""
            )
            return [row[0] for row in cursor.fetchall()]

    def assert_reauthentication_denied(self, decision: str, *, keep_params: bool = True, **claims: Any) -> None:
        body = SUBMIT | {"confirm": self.begin()}
        next_only = urlencode({"next": step_up.CHALLENGE_NEXT_PREFIX + self.challenge})
        self.google_login(self.reauth_url if keep_params else f"/accounts/google/login/?{next_only}", **claims)
        self.assertNotIn(GRANT, self.client.session)
        self.assertNotIn(PENDING, self.client.session)
        with patch.object(controller, "submit") as submit:
            denied = self.client.post(ROOT, body, content_type="application/json")
            self.assertEqual((denied.status_code, denied.json()), (403, {"error": "step_up_required"}))
            submit.assert_not_called()
        # A separate connection sees only committed rows.
        with connections["migrator"].cursor() as cursor:
            cursor.execute(
                """SELECT result, target, detail->>'contract_sha256' FROM audit.platform_event
                   WHERE action = 'devctl.step_up' AND actor = %s AND policy_decision = %s""",
                [f"operator:{self.operator.pk}", decision],
            )
            self.assertEqual(cursor.fetchall(), [("denied", TARGET, DIGEST)])

    def test_reauthentication_without_a_fresh_auth_time_is_refused(self) -> None:
        self.sign_in_with_google()
        now = int(time.time())
        self.assert_reauthentication_denied("missing_oidc_auth_time")
        self.assert_reauthentication_denied("invalid_oidc_auth_time", auth_time=str(now))
        # The browser dropped prompt and max_age, so Google reused its existing session.
        self.assert_reauthentication_denied("stale_oidc_auth_time", keep_params=False, auth_time=now - 60)
        self.assert_reauthentication_denied("future_oidc_auth_time", auth_time=now + 60)

    def test_reauthentication_works_when_login_runs_in_a_transaction(self) -> None:
        self.sign_in_with_google()
        uid = "presence_record_auth_time"

        def nested(*args: Any, **kwargs: Any) -> None:
            with transaction.atomic():
                step_up.record_auth_time(*args, **kwargs)

        def restore() -> None:
            user_logged_in.disconnect(dispatch_uid=uid)
            user_logged_in.connect(step_up.record_auth_time, dispatch_uid=uid)

        self.assertTrue(user_logged_in.disconnect(dispatch_uid=uid))
        self.addCleanup(restore)
        user_logged_in.connect(nested, dispatch_uid=uid)
        self.assert_reauthentication_denied("missing_oidc_auth_time")
        self.begin()
        self.reauthenticate()

    def test_login_without_google_never_creates_a_grant(self) -> None:
        body = SUBMIT | {"confirm": self.begin()}
        self.client.force_login(self.operator)
        self.assertNotIn(GRANT, self.client.session)
        self.assertNotIn(PENDING, self.client.session)
        self.assertEqual(self.decisions(), ["missing_oidc_evidence"])
        with patch.object(controller, "submit") as submit:
            self.assertEqual(self.client.post(ROOT, body, content_type="application/json").status_code, 403)
            self.begin()
            self.reauthenticate()
            grant = self.client.session[GRANT]
            for forged in (
                {k: v for k, v in grant.items() if not k.startswith("oidc_")},
                {k: v for k, v in grant.items() if k != "oidc_provider"},
                {k: v for k, v in grant.items() if k != "oidc_auth_time"},
            ):
                session = self.client.session
                session[GRANT] = forged
                session.save()
                denied = self.client.post(ROOT, body, content_type="application/json")
                self.assertEqual((denied.status_code, denied.json()), (403, {"error": "step_up_required"}))
                self.assertEqual(self.decisions()[-1], "grant_invalid")
            submit.assert_not_called()

    def test_interleaved_tabs_grant_only_their_own_operation(self) -> None:
        self.sign_in_with_google()
        tabs: dict[str, tuple[step_up.Action, str, str, str]] = {
            "a": ("submit", ROOT, "submit", TARGET),
            "b": ("cancel", f"{ROOT}/{RUN}/cancel", "request_cancel", f"devctl:run:{RUN}"),
        }
        for order in ("ba", "ab"):
            with self.subTest(order=order):
                started: dict[str, tuple[str, str, dict[str, Any]]] = {}
                for name in "ab":  # both are waiting at Google before either returns
                    action, *_ = tabs[name]
                    payload = SUBMIT if action == "submit" else {}
                    body = payload | {"confirm": self.begin(action, payload)}
                    state = self.google_start(self.client, self.reauth_url)["state"][0]
                    started[name] = (self.challenge, state, body)
                for name, other in (tuple(order), tuple(order[::-1])):
                    action, url, method, target = tabs[name]
                    _, state, body = started[name]
                    response = self.google_finish(self.client, state, auth_time=int(time.time()))
                    self.assertEqual(response.status_code, 302)
                    grant = self.client.session[GRANT]
                    self.assertEqual((grant["action"], grant["target"]), (action, target))
                    waiting = [started[other][0]] if name == order[0] else []
                    self.assertEqual(list(self.client.session.get(PENDING, {})), waiting)
                    with patch.object(controller, tabs[other][2]) as wrong, patch.object(controller, method) as right:
                        refused = self.client.post(tabs[other][1], started[other][2], content_type="application/json")
                        self.assertEqual(refused.status_code, 403)
                        self.assertEqual(self.client.post(url, body, content_type="application/json").status_code, 200)
                        wrong.assert_not_called()
                        right.assert_called_once()

    def test_missing_or_tampered_challenge_grants_nothing(self) -> None:
        self.sign_in_with_google()
        self.begin()
        login = "/accounts/google/login/"
        real = step_up.CHALLENGE_NEXT_PREFIX + self.challenge
        name = step_up.CHALLENGE_NEXT_PREFIX.strip("/?=")
        for url, decision in (
            (login, "missing_challenge"),
            (f"{login}?{urlencode({'next': '/other'})}", "missing_challenge"),
            (f"{login}?{urlencode({'next': real + 'x'})}", "unknown_challenge"),
            (f"{login}?{urlencode({'next': real + '&' + name + '=' + self.challenge})}", "unknown_challenge"),
        ):
            with self.subTest(url=url):
                state = self.google_start(self.client, url)["state"][0]
                # The callback's own query string is browser-controlled and must not supply the challenge.
                forged = {"next": real, name: self.challenge}
                response = self.google_finish(self.client, state, forged, auth_time=int(time.time()))
                self.assertEqual(response.status_code, 302)
                self.assertNotIn(GRANT, self.client.session)
                self.assertEqual(list(self.client.session[PENDING]), [self.challenge])
                self.assertEqual(self.decisions()[-1], decision)
        self.reauthenticate()
        # A used challenge is gone.
        self.google_login(self.reauth_url, auth_time=int(time.time()))
        self.assertNotIn(GRANT, self.client.session)
        self.assertEqual(self.decisions()[-1], "unknown_challenge")

    def test_consumption_refuses_to_join_a_transaction(self) -> None:
        confirm = self.begin()
        self.reauthenticate()
        grant = self.client.session[GRANT]
        outer: tuple[Any, ...] = (transaction.atomic, manual_transaction)
        for begin in outer:
            request = HttpRequest()
            request.session = SessionStore(self.client.session.session_key)
            context: AbstractContextManager[Any] = begin()
            with (
                self.subTest(outer=begin.__name__),
                context,
                self.assertRaisesRegex(step_up.StepUpError, "step_up_requires_autocommit"),
            ):
                step_up.verify_and_consume_step_up(
                    request,
                    actor=f"operator:{self.operator.pk}",
                    user_id=self.operator.pk,
                    action="submit",
                    target=TARGET,
                    contract_sha256=DIGEST,
                    expected_confirm=confirm,
                    provided_confirm=confirm,
                )
        self.assertEqual(self.client.session[GRANT], grant)
        self.assertFalse(Session.objects.filter(session_key__startswith="used").exists())
        # Sessionless consumption and durable audit writes must refuse disabled autocommit too.
        unsaved_req = HttpRequest()
        unsaved_req.session = SessionStore()
        unsaved_req.session[GRANT] = dict(grant)
        with manual_transaction():
            with self.assertRaisesRegex(step_up.StepUpError, "step_up_requires_autocommit"):
                step_up.verify_and_consume_step_up(
                    unsaved_req,
                    actor=f"operator:{self.operator.pk}",
                    user_id=self.operator.pk,
                    action="submit",
                    target=TARGET,
                    contract_sha256=DIGEST,
                    expected_confirm=confirm,
                    provided_confirm=confirm,
                )
            with self.assertRaisesRegex(step_up.StepUpError, "step_up_requires_autocommit"):
                step_up.record_step_up_audit(
                    actor=f"operator:{self.operator.pk}",
                    action="submit",
                    result="denied",
                    target=TARGET,
                    decision="grant_invalid",
                    durable=True,
                )
        self.assertIn(GRANT, unsaved_req.session)

    @override_settings(
        # settings.py asks for select_account on ordinary logins; the step-up URL must replace it.
        SOCIALACCOUNT_PROVIDERS={"google": {**PROVIDERS["google"], "AUTH_PARAMS": {"prompt": "select_account"}}}
    )
    def test_google_reauthentication_rotates_cookie_and_grants_one_submit(self) -> None:
        self.sign_in_with_google()
        self.assertAlmostEqual(self.client.session[AUTH], time.time(), delta=10)
        self.assertNotIn(GRANT, self.client.session)
        with patch.object(controller, "submit") as submit:
            denied = self.client.post(ROOT, SUBMIT | {"confirm": CONFIRM}, content_type="application/json")
            self.assertEqual((denied.status_code, denied.json()), (403, {"error": "step_up_required"}))
            body = SUBMIT | {"confirm": self.begin()}
            stolen = Client()
            name = settings.SESSION_COOKIE_NAME
            stolen.cookies[name] = self.client.cookies[name].value
            auth_time = int(time.time())
            query = self.google_login(self.reauth_url, auth_time=auth_time)
            self.assertEqual((query["prompt"], query["max_age"]), (["login"], ["0"]))
            self.assertEqual(query["claims"], ['{"id_token":{"auth_time":{"essential":true}}}'])
            self.assertNotEqual(stolen.cookies[name].value, self.client.cookies[name].value)
            self.assertFalse(SessionStore().exists(stolen.cookies[name].value))
            self.assertEqual(stolen.post(ROOT, body, content_type="application/json").status_code, 403)
            submit.assert_not_called()
            self.assertEqual(self.client.session[GRANT]["oidc_auth_time"], auth_time)
            self.assertEqual(self.client.post(ROOT, body, content_type="application/json").status_code, 200)
            self.assertNotIn(GRANT, self.client.session)
            replay = self.client.post(ROOT, body, content_type="application/json")
            self.assertEqual((replay.status_code, replay.json()), (403, {"error": "step_up_required"}))
            submit.assert_called_once()
        with connections["migrator"].cursor() as cursor:
            cursor.execute(
                """SELECT detail->>'oidc_auth_time' FROM audit.platform_event
                   WHERE action = 'devctl.step_up' AND policy_decision = 'step_up_verified'"""
            )
            self.assertEqual(cursor.fetchall(), [(str(auth_time),)])

    def test_stale_session_save_cannot_restore_consumed_grant(self) -> None:
        body = SUBMIT | {"confirm": self.begin()}
        self.reauthenticate()
        session = self.client.session
        grant_id = session[GRANT]["grant_id"]
        row = Session.objects.get(session_key=session.session_key)
        stale = row.session_data
        with patch.object(controller, "submit") as submit:
            self.assertEqual(self.client.post(ROOT, body, content_type="application/json").status_code, 200)
            self.assertNotIn(GRANT, self.client.session)
            marker = Session.objects.get(session_key__startswith="used")
            self.assertEqual((marker.session_key, len(marker.session_key)), (tombstone_key(grant_id), 40))
            self.assertEqual((marker.session_data, marker.expire_date), ("", row.expire_date))
            # A concurrent request loaded this snapshot before consumption and saved it afterwards.
            Session.objects.filter(pk=row.pk).update(session_data=stale)
            self.assertEqual(self.client.session[GRANT]["grant_id"], grant_id)
            replay = self.client.post(ROOT, body, content_type="application/json")
            self.assertEqual((replay.status_code, replay.json()), (403, {"error": "step_up_required"}))
            submit.assert_called_once()
        with connections["migrator"].cursor() as cursor:
            cursor.execute(
                """SELECT policy_decision FROM audit.platform_event
                   WHERE action = 'devctl.step_up' AND result = 'denied' AND detail->>'grant_id' = %s""",
                [grant_id],
            )
            self.assertEqual(cursor.fetchall(), [("grant_already_consumed",)])

    def test_concurrent_posts_consume_once(self) -> None:
        confirm = self.begin()
        name = settings.SESSION_COOKIE_NAME
        old = self.client.cookies[name].value
        self.reauthenticate()
        self.assertFalse(SessionStore().exists(old))
        cookie = self.client.cookies[name].value
        barrier = threading.Barrier(2, timeout=10)
        verify = step_up.verify_and_consume_step_up

        def simultaneous(request: HttpRequest, **kwargs: Any) -> str:
            # Both requests have loaded and checked the same grant before either locks the row.
            barrier.wait()
            return verify(request, **kwargs)

        def post() -> tuple[int, str | None]:
            try:
                client = Client()
                client.cookies[name] = cookie
                response = client.post(ROOT, SUBMIT | {"confirm": confirm}, content_type="application/json")
                return response.status_code, response.json().get("error")
            finally:
                connections.close_all()

        with (
            patch.object(step_up, "verify_and_consume_step_up", side_effect=simultaneous),
            patch.object(controller, "submit") as submit,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            futures = [pool.submit(post) for _ in range(2)]
            self.assertCountEqual([f.result(timeout=20) for f in futures], [(200, None), (403, "step_up_required")])
            submit.assert_called_once()
        self.assertNotIn(GRANT, self.client.session)
        with connections["migrator"].cursor() as cursor:
            cursor.execute(
                "SELECT policy_decision FROM audit.platform_event WHERE action = 'devctl.step_up' AND actor = %s",
                [f"operator:{self.operator.pk}"],
            )
            self.assertCountEqual(
                cursor.fetchall(), [("step_up_initiated",), ("step_up_verified",), ("grant_already_consumed",)]
            )

    def test_durable_decisions_for_each_mutation(self) -> None:
        cases: tuple[tuple[step_up.Action, str, dict[str, Any], str], ...] = (
            ("submit", "submit", SUBMIT, CONFIRM),
            ("cancel", "request_cancel", {}, f"cancel:{RUN}"),
            (
                "resume",
                "requeue",
                {"execution_profile_id": "p2"},
                step_up.expected_confirmation("resume", run_id=RUN, execution_profile_id="p2"),
            ),
        )
        for action, method, payload, confirmation in cases:
            url = ROOT if action == "submit" else f"{ROOT}/{RUN}/{action}"
            target = TARGET if action == "submit" else f"devctl:run:{RUN}"
            with self.subTest(action=action), patch.object(controller, method) as mutation:
                response = self.client.post(url, b"{", content_type="application/json")
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.json(), {"error": "step_up_required"})
                self.assertEqual(self.begin(action, payload), confirmation)
                self.reauthenticate()
                response = self.client.post(
                    url, payload | {"confirm": "private-value"}, content_type="application/json"
                )
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.json(), {"error": "confirmation_required"})
                mutation.assert_not_called()
                response = self.client.post(url, payload | {"confirm": confirmation}, content_type="application/json")
                self.assertEqual(response.status_code, 200)
                mutation.assert_called_once()
                # A separate connection sees only committed rows. Runtime cannot SELECT platform events.
                with connections["migrator"].cursor() as cursor:
                    cursor.execute(
                        """SELECT result, policy_decision, target, detail::text FROM audit.platform_event
                           WHERE action = 'devctl.step_up' AND actor = %s AND authority_source = 'session'
                           AND detail->>'control_action' = %s""",
                        [f"operator:{self.operator.pk}", action],
                    )
                    rows = cursor.fetchall()
                self.assertCountEqual(
                    [row[:3] for row in rows],
                    [
                        ("denied", "grant_missing", "devctl:submit" if action == "submit" else target),
                        ("denied", "confirmation_mismatch", target),
                        ("success", "step_up_initiated", target),
                        ("success", "step_up_verified", target),
                    ],
                )
                for *_, detail in rows:
                    self.assertNotIn("private-value", detail)
                    self.assertNotIn(confirmation, detail)
                    self.assertNotIn("confirm", json.loads(detail))


class DispatchTests(SimpleTestCase):
    def setUp(self) -> None:
        self.key = secrets.token_urlsafe(32).encode()
        self.cache = dispatch.MemoryReplayCache()
        self.fields: dict[str, Any] = {
            "action": "start",
            "run_id": str(RUN),
            "task_id": "R0-011",
            "execution_profile_id": "p1",
            "spec_sha256": "a" * 64,
            "run_contract_sha256": "c" * 64,
            "start_commit": "b" * 40,
            "actor": "operator:test",
            "now": NOW,
            "signing_key": self.key,
        }
        self.envelope = dispatch.sign_dispatch(**self.fields)
        self.policies = {
            name: controller.GatePolicy(revision=2, commands=[["true"]]) for name in ("r0-default", "other")
        }

    def make_run(self, **changes: Any) -> DevelopmentRun:
        fields: dict[str, Any] = {
            "id": RUN,
            "task_id": "R0-011",
            "execution_profile_id": "p1",
            "spec_path": "specs/R0/R0-011-openhands-prime-controller.md",
            "spec_sha256": "a" * 64,
            "start_commit": "b" * 40,
            "profile_revision": 1,
            "pins": {"credential_class": "SUBSCRIPTION"},
            "sandbox_profile_id": "dev-worker@1",
            "gate_policy_id": "r0-default",
            "gate_policy_revision": 2,
            "allowed_paths": ["src/*"],
            "allowed_tools": ["read"],
            "network": "provider-only",
            "limits": {"tokens": 10},
            "worker_session_id": "session-1",
        }
        return DevelopmentRun(**(fields | changes))

    def verify(self, **changes: Any) -> dispatch.DispatchRequest:
        args: dict[str, Any] = {
            "headers": self.envelope.headers,
            "body": self.envelope.body,
            "signing_key": self.key,
            "replay_cache": self.cache,
            "expected_audience": "worker-vm",
            "now": NOW,
        }
        return dispatch.verify_dispatch(**(args | changes))

    def reject(self, reason: str, **changes: Any) -> None:
        with self.assertRaises(dispatch.DispatchRejected) as caught:
            self.verify(**changes)
        self.assertEqual(caught.exception.reason, reason)

    def signed_body(self, raw: bytes) -> dict[str, Any]:
        # Sign independently to exercise the decoder with authenticated malformed messages.
        mac = hmac.new(self.key, b"presence-devctl-dispatch-v1\n" + raw, "sha256").hexdigest()
        return {"body": raw, "headers": self.envelope.headers | {dispatch.HEADER_SIGNATURE: f"sha256={mac}"}}

    def rewritten(self, **changes: Any) -> dict[str, Any]:
        fields = json.loads(self.envelope.body) | changes
        return self.signed_body(json.dumps(fields, sort_keys=True, separators=(",", ":")).encode())

    def test_round_trip_and_rotation(self) -> None:
        self.assertEqual(self.verify(), self.envelope.request)
        self.assertEqual(self.envelope.request.expires_at, NOW + 60)
        run = self.make_run(execution_profile_id="π", spec_sha256="b" * 64, start_commit="e" * 40)
        actions: tuple[tuple[dispatch.Action, str], ...] = (
            ("resume", "schedule:night"),
            ("cancel", "controller:local"),
        )
        for action, actor in actions:
            signed = dispatch.dispatch_from_run(
                run, action=action, actor=actor, key_id="next.2", signing_key=self.key, now=NOW, ttl_seconds=120
            )
            headers = [(k.swapcase(), v) for k, v in signed.headers.items() if k != "Content-Type"]
            headers.append(("content-type", "Application/JSON; Charset=UTF-8"))
            request = self.verify(
                headers=headers,
                body=bytearray(signed.body),
                signing_key=None,
                keyring={"default": secrets.token_urlsafe(32), "next.2": self.key},
            )
            self.assertEqual(request, signed.request)
            self.assertEqual(request.run_id, str(run.id))
            self.assertEqual((request.action, request.actor), (action, actor))
            for name in ("task_id", "spec_sha256", "start_commit", "execution_profile_id"):
                self.assertEqual(getattr(request, name), getattr(run, name))
            self.assertTrue(signed.body.isascii())

    def test_signing_key_configuration(self) -> None:
        name = "PRESENCE_DEVCTL_SIGNING_KEY"
        with patch.dict(os.environ), self.settings(PRESENCE_DEVCTL_SIGNING_KEY=None):
            os.environ.pop(name, None)
            with self.assertRaisesRegex(dispatch.DispatchConfigError, "signing_key_missing"):
                dispatch.resolve_signing_key()
            with self.assertRaisesRegex(dispatch.DispatchConfigError, "signing_key_missing"):
                dispatch.DatabaseReplayCache()  # no fallback to SECRET_KEY
            os.environ[name] = secrets.token_urlsafe(32)
            self.assertEqual(dispatch.resolve_signing_key(), os.environ[name].encode())
            with self.settings(PRESENCE_DEVCTL_SIGNING_KEY=self.key):
                self.assertEqual(dispatch.resolve_signing_key(), self.key)
                self.assertEqual(
                    dispatch.resolve_signing_key("π" + os.environ[name]), ("π" + os.environ[name]).encode()
                )
        for bad in (
            "",
            b"",
            b"x" * 31,
            " " * 40,
            b"\t" * 32,
            "A" * 32,
            b"\x00" * 32,
            "abcd" * 10,
            self.key + b" ",
            b" " + self.key,
        ):
            with self.subTest(key=bad), self.assertRaises(dispatch.DispatchConfigError):
                dispatch.resolve_signing_key(bad)
        secret = secrets.token_urlsafe(32)
        fallback = secrets.token_urlsafe(32)
        with self.settings(SECRET_KEY=secret, SECRET_KEY_FALLBACKS=[fallback]):
            for value in (secret, secret.encode(), secret + "\n", fallback, fallback.encode(), " " + fallback):
                with self.assertRaisesRegex(dispatch.DispatchConfigError, "signing_key_reuses_secret_key"):
                    dispatch.resolve_signing_key(value)
            with self.assertRaisesRegex(dispatch.DispatchConfigError, "signing_key_reuses_secret_key"):
                self.verify(signing_key=None, keyring={"default": self.key, "old": secret})
        with self.assertRaisesRegex(dispatch.DispatchConfigError, "signing_key_invalid"):
            self.verify(signing_key=b"short")

    def test_signing_key_distinct_bytes(self) -> None:
        for key in (secrets.token_hex(32), "0123456789abcde" * 4 + "0123", "01234567" * 8):
            self.assertEqual(dispatch.validate_signing_key(key), key.encode())
        for weak in ("0101" * 8, "abcdef" * 6, "0123456" * 10):
            with self.assertRaisesRegex(dispatch.DispatchConfigError, "signing_key_invalid"):
                dispatch.validate_signing_key(weak)

    def test_browser_headers_on_signed_messages(self) -> None:
        for name in (
            "Cookie",
            "Set-Cookie",
            "Origin",
            "Referer",
            "Sec-Fetch-Site",
            "Sec-Fetch-Mode",
            "Sec-Fetch-Dest",
            "Sec-Fetch-User",
            "X-CSRFToken",
            "X-XSRF-Token",
            "Authorization",
            "X-Session-Id",
            "X-Custom-Cookie",
            "Proxy-Authorization",
            "X-CSRF-Token",
            "X-XSRFToken",
            "Sec-CH-UA",
            "Sec-Purpose",
            "Sec-Fetch-Storage-Access",
            "Access-Control-Request-Method",
            "X-Requested-With",
            "X-Forwarded-For",
            "Forwarded",
            "X-Auth-Token",
            "X-Api-Key",
        ):
            for value in ("", "present"):
                with self.subTest(name=name, value=value):
                    self.reject("browser_request_forbidden", headers=self.envelope.headers | {name.swapcase(): value})
        self.reject("browser_request_forbidden", headers={"Origin": ""}, body=b"")
        self.assertEqual(self.verify(), self.envelope.request)

    def test_header_and_body_requirements(self) -> None:
        headers = self.envelope.headers
        self.reject("unexpected_header", headers=headers | {"X-Arbitrary-Custom": "x"})
        for invalid in ("Bad:Header", "Bad Name", "Bad\nName", "Bad_Name"):
            self.reject("invalid_header_name", headers=headers | {invalid: "x"})
        for invalid in ("\x00", "\x1b", "\t", "\x7f"):
            self.reject("invalid_header_value", headers=headers | {"Host": "a" + invalid + "b"})
        self.reject("duplicate_header", headers=[*headers.items(), ("content-type", "application/json")])
        self.reject("body_too_large", body=b"x" * 16385, headers={})
        for empty in (b"", "", None):
            self.reject("empty_body", body=empty)
        for name, error in (
            ("Content-Type", "invalid_content_type"),
            (dispatch.HEADER_VERSION, "unsupported_version"),
            (dispatch.HEADER_KEY_ID, "missing_key_id"),
            (dispatch.HEADER_SIGNATURE, "invalid_signature_format"),
        ):
            self.reject(error, headers={k: v for k, v in headers.items() if k != name})
        for invalid in ("text/plain", "application/json; charset=latin-1", "application/json; charset=utf-8; foo"):
            self.reject("invalid_content_type", headers=headers | {"Content-Type": invalid})
        self.reject("unsupported_version", headers=headers | {dispatch.HEADER_VERSION: "v2"})
        self.reject("invalid_key_id", headers=headers | {dispatch.HEADER_KEY_ID: "a/b"})
        self.reject("unknown_key_id", signing_key=None, keyring={"new": self.key})
        self.reject("unknown_key_id", headers=headers | {dispatch.HEADER_KEY_ID: "new"})
        self.reject("key_id_mismatch", expected_key_id="new", headers=headers | {dispatch.HEADER_KEY_ID: "new"})
        self.assertEqual(self.verify(), self.envelope.request)

    def test_integrity_before_json(self) -> None:
        headers = self.envelope.headers
        signature = headers[dispatch.HEADER_SIGNATURE]
        for invalid in (signature.upper(), signature[:-1], signature[7:], "sha256=" + "A" * 64):
            self.reject("invalid_signature_format", headers=headers | {dispatch.HEADER_SIGNATURE: invalid})
        self.reject("invalid_signature", signing_key=secrets.token_urlsafe(32))
        self.reject("invalid_signature", body=b"{")
        for name in (
            "task_id",
            "execution_profile_id",
            "actor",
            "start_commit",
            "spec_sha256",
            "audience",
            "run_contract_sha256",
        ):
            body = bytearray(self.envelope.body)
            prefix = f'"{name}":"'.encode()
            body[body.index(prefix) + len(prefix)] ^= 1
            self.reject("invalid_signature", body=body)
        self.assertEqual(self.verify(), self.envelope.request)

    def test_authenticated_json_is_strict_and_canonical(self) -> None:
        raw = self.envelope.body
        self.reject("non_canonical_body", **self.signed_body(raw + b" "))
        self.reject("duplicate_json_key", **self.signed_body(b'{"action":"cancel",' + raw[1:]))
        self.reject("invalid_schema", **self.rewritten(extra=True))
        missing = json.loads(raw)
        del missing["version"]
        self.reject("invalid_schema", **self.signed_body(json.dumps(missing).encode()))
        self.reject("invalid_schema", **self.signed_body(b"[]"))
        for invalid in (b"{", b"\xff", b"NaN", b"Infinity", b"-Infinity", b"[" * 2000):
            self.reject("invalid_json", **self.signed_body(invalid))
        self.reject("unsupported_version", **self.rewritten(version="v2"))
        self.reject("invalid_timestamp", **self.rewritten(issued_at=True))
        self.reject("invalid_timestamp", **self.rewritten(expires_at=NOW + 1.0))
        self.assertEqual(self.verify(), self.envelope.request)

    def test_malformed_fields_refused_on_both_sides(self) -> None:
        malformed: dict[str, tuple[object, ...]] = {
            "action": ("submit", []),
            "run_id": (str(RUN).upper(), RUN.hex, None),
            "task_id": (" ", "a\x00", "a\n", 42),
            "execution_profile_id": ("", "p\t", "\ud800"),
            "spec_sha256": ("f" * 63, "F" * 64),
            "run_contract_sha256": ("z" * 64, "F" * 64, "a" * 63),
            "audience": ("", "x" * 65, "foo/bar", "x\n", None),
            "start_commit": ("a" * 41, "g" * 64),
            "actor": ("browser:test", "operator:", "schedule:a b", "controller:a\x00"),
            "key_id": ("a/b", "k" * 65, None),
            "nonce": ("", "A" * 31, "b" * 129, "?" * 40),
        }
        for name, values in malformed.items():
            for value in values:
                with self.subTest(field=name, value=value):
                    with self.assertRaises(dispatch.DispatchRejected):
                        dispatch.sign_dispatch(**(self.fields | {name: value}))
                    self.reject(f"invalid_{name}", **self.rewritten(**{name: value}))

    def test_clock_and_ttl(self) -> None:
        for invalid in (True, 1.0, "1", 0, -1, 121):
            with self.subTest(ttl=invalid), self.assertRaisesRegex(dispatch.DispatchRejected, "invalid_ttl"):
                dispatch.sign_dispatch(**(self.fields | {"ttl_seconds": invalid}))
        for expiry in (NOW, NOW - 1):
            self.reject("invalid_ttl", **self.rewritten(expires_at=expiry))
        self.reject("ttl_exceeded", **self.rewritten(expires_at=NOW + 121))
        self.reject("ttl_exceeded", max_ttl_seconds=59)
        self.reject("issued_in_future", now=NOW - 16)
        self.reject("issued_in_future", now=NOW - 1, max_skew_seconds=0)
        self.reject("expired", now=NOW + 60)
        self.reject("expired", now=NOW + 61)
        self.assertEqual(self.verify(now=NOW - 15), self.envelope.request)

    def test_consume_only_after_all_checks(self) -> None:
        cache = Mock()
        self.reject("expired", replay_cache=cache, now=NOW + 60)
        self.reject("invalid_schema", replay_cache=cache, **self.rewritten(extra=1))
        self.reject("invalid_signature", replay_cache=cache, body=b"bad")
        cache.consume.assert_not_called()
        self.verify(replay_cache=cache)
        cache.consume.assert_called_once_with(
            f"default:{self.envelope.request.nonce}",
            expires_at=NOW + 75,
            now=NOW,
            dispatch_expires_at=NOW + 60,
            now_exact=float(NOW),
        )

    def test_verifier_limits_can_only_be_tightened(self) -> None:
        for limits in ({"max_skew_seconds": -1}, {"max_skew_seconds": 16}, {"max_ttl_seconds": 121}):
            with self.subTest(limits=limits), self.assertRaises(dispatch.DispatchConfigError):
                self.verify(**limits)
        self.assertEqual(self.verify(max_skew_seconds=0, max_ttl_seconds=60), self.envelope.request)

    def test_flood_replay_capacity_and_expiry(self) -> None:
        self.cache = dispatch.MemoryReplayCache(max_entries=1)
        for i in range(50):
            self.reject(
                "invalid_signature", headers=self.envelope.headers | {dispatch.HEADER_SIGNATURE: f"sha256={i:064x}"}
            )
        self.verify()
        self.reject("replayed_nonce")
        other = self.rewritten(nonce="x" * 32, issued_at=NOW + 60, expires_at=NOW + 120)
        self.reject("replay_cache_full", now=NOW + 74, **other)
        self.reject("replayed_nonce", now=NOW + 59)
        self.assertEqual(self.verify(now=NOW + 75, **other).nonce, "x" * 32)

    def test_single_key_and_keyring_are_exclusive(self) -> None:
        self.reject("unknown_key_id", expected_key_id="next")
        with self.assertRaisesRegex(dispatch.DispatchConfigError, "ambiguous_signing_key_config"):
            self.verify(keyring={"default": self.key})
        for ring in ({"default": self.key, "bad id": self.key}, {"default": self.key, "old": b"weak"}):
            with self.assertRaises(dispatch.DispatchConfigError):
                self.verify(signing_key=None, keyring=ring)
        self.assertEqual(self.verify(), self.envelope.request)

    def test_contract_and_audience_checked_before_consumption(self) -> None:
        self.reject("audience_mismatch", expected_audience="other")
        self.reject("run_contract_mismatch", expected_run_contract_sha256="d" * 64)
        self.assertEqual(self.verify(expected_run_contract_sha256="c" * 64), self.envelope.request)

    def test_worker_requires_a_fresh_dispatch_for_exact_run_and_action(self) -> None:
        executor = Mock()
        worker = dispatch.SignedWorkerAdapter(
            executor,
            expected_audience="worker-vm",
            replay_cache=self.cache,
            signing_key=self.key,
            gate_policies=self.policies,
        )

        actions: tuple[dispatch.Action, ...] = ("start", "resume", "cancel")
        for action in actions:
            run = self.make_run(worker_session_id="" if action == "start" else "session-1")

            def sign(
                act: dispatch.Action, audience: str = "worker-vm", target: DevelopmentRun = run
            ) -> dispatch.SignedDispatch:
                return dispatch.dispatch_from_run(
                    target, action=act, actor="operator:test", signing_key=self.key, audience=audience
                )

            method = getattr(worker, action)
            with self.assertRaisesRegex(dispatch.DispatchRejected, "signed_dispatch_required"):
                method(run)
            with self.assertRaisesRegex(dispatch.DispatchRejected, "audience_mismatch"):
                method(run, sign(action, "another-worker"))
            # Misrouting must leave this same envelope usable by the correct method and run.
            signed = sign(action)
            wrong_method = worker.cancel if action != "cancel" else worker.resume
            with self.assertRaisesRegex(dispatch.DispatchRejected, "action_mismatch"):
                wrong_method(run, signed)
            for wrong_id in (uuid.uuid4(), None):
                with (
                    patch.object(run, "id", wrong_id),
                    self.assertRaisesRegex(dispatch.DispatchRejected, "run_id_mismatch"),
                ):
                    method(run, signed)
            for name, value in (
                ("pins", {"credential_class": "API"}),
                ("profile_revision", 2),
                ("gate_policy_id", "other"),
                ("gate_policy_revision", 3),
                ("allowed_paths", ["*"]),
                ("allowed_tools", ["write"]),
                ("network", "open"),
                ("limits", {"tokens": 11}),
                ("spec_path", "specs/other.md"),
                ("sandbox_profile_id", "other-sandbox"),
                ("worker_session_id", "other-session"),
            ):
                if name == "gate_policy_revision" and action != "cancel":
                    reason = "gate_policy_revision_mismatch"
                elif name == "worker_session_id" and action == "start":
                    reason = "invalid_worker_session_id"
                else:
                    reason = "run_contract_mismatch"
                with patch.object(run, name, value), self.assertRaisesRegex(dispatch.DispatchRejected, reason):
                    method(run, signed)
            self.assertFalse(executor.mock_calls)
            method(run, signed)
            with self.assertRaisesRegex(dispatch.DispatchRejected, "replayed_nonce"):
                method(run, signed)
            getattr(executor, action).assert_called_once_with(run)
            executor.reset_mock()

    def test_malformed_run_fields_refused_when_signing_and_verifying(self) -> None:
        invalid: dict[str, tuple[object, ...]] = {
            "profile_revision": (0, -1, None, True, "1"),
            "pins": ({}, None, "harness"),
            "allowed_paths": ([], None, "src/*", [""], [" "], ["a\n"]),
            "spec_path": (
                *("", " ", None, "/etc/passwd", "../x.md", "specs/../x.md", "./x.md", "specs//x.md", "specs/"),
                *("specs\\x.md", "specs/x\0.md", "specs/x\n.md", " specs/x.md", "specs/ /x.md"),
            ),
            "sandbox_profile_id": ("", " ", None, "a b", "a/b", "-a", "a\n", "a" * 101),
            "gate_policy_id": ("", " ", None, "a\0"),
            "gate_policy_revision": (0, -1, None, True, 2.0, "2"),
            "worker_session_id": (" ", None, "a\0", "a\n"),
        }
        executor = Mock()
        worker = dispatch.SignedWorkerAdapter(executor, "worker-vm", self.cache, self.policies, signing_key=self.key)
        actions: tuple[dispatch.Action, ...] = ("start", "resume", "cancel")
        for action in actions:
            run = self.make_run(worker_session_id="" if action == "start" else "session-1")
            signed = dispatch.dispatch_from_run(run, action=action, actor="operator:test", signing_key=self.key)
            for name, values in invalid.items():
                if (name, action) == ("worker_session_id", "resume"):
                    cases = (*values, "")
                elif (name, action) == ("worker_session_id", "start"):
                    cases = (*values, "existing-session")
                else:
                    cases = values
                for value in cases:
                    with self.subTest(action=action, field=name, value=value), patch.object(run, name, value):
                        with self.assertRaisesRegex(dispatch.DispatchRejected, f"invalid_{name}"):
                            dispatch.dispatch_from_run(run, action=action, actor="operator:test", signing_key=self.key)
                        with self.assertRaisesRegex(dispatch.DispatchRejected, f"invalid_{name}"):
                            dispatch.verify_dispatch_for_run(
                                run,
                                headers=signed.headers,
                                body=signed.body,
                                replay_cache=self.cache,
                                expected_audience="worker-vm",
                                expected_action=action,
                                signing_key=self.key,
                            )
                        with self.assertRaises(dispatch.DispatchRejected):
                            getattr(worker, action)(run, signed)
            executor.assert_not_called()
            self.assertFalse(executor.mock_calls)
            getattr(worker, action)(run, signed)  # none of the refusals used up the nonce
            executor.reset_mock()

    def test_missing_run_attributes_fail_loudly(self) -> None:
        complete = {
            f.attname: getattr(self.make_run(worker_session_id=""), f.attname)
            for f in DevelopmentRun._meta.concrete_fields
        }
        for name in (
            "profile_revision",
            "pins",
            "allowed_paths",
            "spec_path",
            "sandbox_profile_id",
            "gate_policy_id",
            "gate_policy_revision",
            "worker_session_id",
        ):
            partial: Any = SimpleNamespace(**{k: v for k, v in complete.items() if k != name})
            with self.subTest(missing=name), self.assertRaisesRegex(AttributeError, name):
                dispatch.dispatch_from_run(partial, action="start", actor="operator:test", signing_key=self.key)

    def test_gate_policy_must_be_the_pinned_revision(self) -> None:
        start_run = self.make_run(worker_session_id="")
        resume_run = self.make_run(worker_session_id="session-1")
        policy = self.policies["r0-default"]
        self.assertIs(dispatch.require_pinned_gate_policy(start_run, self.policies), policy)
        executor = Mock()
        newer = {"r0-default": controller.GatePolicy(revision=3, commands=policy.commands)}
        configured: tuple[tuple[dict[str, controller.GatePolicy], str], ...] = (
            ({}, "unknown_gate_policy"),
            (newer, "gate_policy_revision_mismatch"),
        )
        for policies, reason in configured:
            worker = dispatch.SignedWorkerAdapter(executor, "worker-vm", self.cache, policies, signing_key=self.key)

            def sign(target: DevelopmentRun, action: dispatch.Action) -> dispatch.SignedDispatch:
                return dispatch.dispatch_from_run(target, action=action, actor="operator:test", signing_key=self.key)

            for method, target, action in ((worker.start, start_run, "start"), (worker.resume, resume_run, "resume")):
                with self.assertRaisesRegex(dispatch.DispatchRejected, reason):
                    method(target, sign(target, action))  # type: ignore[arg-type]
            self.assertFalse(executor.mock_calls)
            worker.cancel(resume_run, sign(resume_run, "cancel"))  # stopping a worker never depends on the gate config
            executor.cancel.assert_called_once_with(resume_run)
            executor.reset_mock()

    def test_signed_dispatch_reaches_the_process_adapter_as_a_run_spec(self) -> None:
        contract = "# R0-011 π"
        run = self.make_run(
            worker_session_id="",
            spec_sha256=hashlib.sha256(contract.encode()).hexdigest(),
            pins={
                "harness": "fake",
                "harness_version": "1.2.3",
                "provider_model_id": "model-1",
                "reasoning": {"effort": "high"},
                "credential_class": "API",
            },
        )
        config = controller.Config(
            repo=Path("repo"),
            work_root=Path("/work"),
            harness_commands={"fake": ["fake-harness"]},
            gate_policies=self.policies,
            worker_env={"KEY_REF": "dev"},
        )
        spec = RunSpec(
            run_id=str(RUN),
            task_contract=contract,
            workspace=Path(f"/work/{RUN}/workspace"),
            session_dir=Path(f"/work/{RUN}/session"),
            harness_version="1.2.3",
            provider_model_id="model-1",
            reasoning={"effort": "high"},
            credential_class="API",
            allowed_tools=["read"],
            env={"KEY_REF": "dev"},
            limits=Limits(tokens=10),
        )
        process = Mock(spec=adapters.ProcessWorkerAdapter)
        process.start.return_value = "session-1"
        process.resume.return_value = "session-1"
        process.stop_tree.return_value = True
        harness = Mock(return_value=process)
        self.enterContext(patch.dict(adapters.ADAPTERS, {"fake": harness}))
        show = self.enterContext(patch.object(git, "show", return_value=contract.encode()))
        kill = self.enterContext(patch.object(dispatch, "kill_run_processes", return_value=True))
        executor = dispatch.SignedProcessExecutor(config)
        worker = dispatch.SignedWorkerAdapter(executor, "worker-vm", self.cache, self.policies, signing_key=self.key)

        def sign(action: dispatch.Action) -> dispatch.SignedDispatch:
            return dispatch.dispatch_from_run(run, action=action, actor="operator:test", signing_key=self.key)

        steps: tuple[tuple[dispatch.Action, Any, tuple[Any, ...], Any], ...] = (
            ("start", process.start, (spec,), "session-1"),
            ("cancel", process.stop_tree, (), True),
            ("resume", process.resume, (spec, "session-1"), "session-1"),
        )
        for action, call, args, result in steps:
            with self.subTest(action=action):
                process.reset_mock()
                method = getattr(worker, action)
                signed = sign(action)
                forged = dispatch.SignedDispatch(
                    signed.request, signed.headers | {dispatch.HEADER_SIGNATURE: "sha256=" + "0" * 64}, signed.body
                )
                for bad, reason in ((None, "signed_dispatch_required"), (forged, "invalid_signature")):
                    with self.assertRaisesRegex(dispatch.DispatchRejected, reason):
                        method(run, bad)
                self.assertFalse(process.mock_calls)
                self.assertEqual(method(run, signed), result)
                call.assert_called_once_with(*args)
                with self.assertRaisesRegex(dispatch.DispatchRejected, "replayed_nonce"):
                    method(run, signed)
                self.assertEqual(len(process.mock_calls), 1)
                if action == "start":
                    run.worker_session_id = "session-1"
        harness.assert_called_with(["fake-harness"])
        show.assert_called_with(Path("repo"), run.start_commit, run.spec_path)

        # The run now has a live worker, so a second one is refused.
        process.reset_mock()
        with self.assertRaisesRegex(dispatch.DispatchRejected, "worker_already_running"):
            worker.resume(run, sign("resume"))
        # A worker that did not stop stays registered, so another cancel can reach it.
        process.stop_tree.return_value = False
        self.assertFalse(worker.cancel(run, sign("cancel")))
        self.assertIn(RUN, executor.workers)
        process.stop_tree.return_value = True
        self.assertTrue(worker.cancel(run, sign("cancel")))
        kill.assert_not_called()
        # A restarted executor ignores unsigned worker_host/process_group_id and signals only verified run markers.
        run.worker_host = "any-host"
        run.process_group_id = 99999
        self.assertTrue(worker.cancel(run, sign("cancel")))
        kill.assert_called_once_with(str(RUN), None)
        # Concurrent starts for the same run must serialize so only one worker is ever launched.
        run.worker_session_id = ""
        entered = threading.Event()
        release = threading.Event()
        started_count = 0

        def slow_start(run_spec: RunSpec) -> str:
            nonlocal started_count
            started_count += 1
            entered.set()
            release.wait(timeout=5)
            return "session-1"

        process.start.side_effect = slow_start
        s1, s2 = sign("start"), sign("start")
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(worker.start, run, s1)
            self.assertTrue(entered.wait(timeout=5))
            f2 = pool.submit(worker.start, run, s2)
            time.sleep(0.05)
            release.set()
            outcomes: list[str] = []
            for fut in (f1, f2):
                try:
                    outcomes.append(fut.result(timeout=5))
                except dispatch.DispatchRejected as err:
                    outcomes.append(err.reason)
        self.assertCountEqual(outcomes, ["session-1", "worker_already_running"])
        self.assertEqual(started_count, 1)
        executor.workers.clear()
        process.start.side_effect = None
        # The spec text itself must be the one that was signed.
        process.reset_mock()
        for content in (b"# changed", None):
            show.return_value = content
            with self.assertRaisesRegex(dispatch.DispatchRejected, "spec_sha256_mismatch"):
                worker.start(run, sign("start"))
        self.assertFalse(process.mock_calls)

    def test_rollback_cannot_revive_evicted_nonce(self) -> None:
        self.verify()
        self.assertTrue(self.cache.consume("later", NOW + 180, now=NOW + 90))
        self.reject("replayed_nonce", now=NOW + 10)

    def test_concurrent_consume_has_a_single_winner(self) -> None:
        barrier = threading.Barrier(2, timeout=5)
        lock = self.cache._lock

        class InterleavedSet(set[str]):
            def add(self, key: str) -> None:
                # Without mutual exclusion, force both callers past the membership test before either inserts.
                if not lock.locked():
                    barrier.wait()
                super().add(key)

        def consume() -> bool:
            barrier.wait()
            return self.cache.consume("one", NOW + 60, now=NOW)

        self.cache._live = InterleavedSet()
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(consume) for _ in range(2)]
            results = [future.result() for future in futures]
        self.assertCountEqual(results, [True, False])

    def test_database_cache_refuses_bad_arguments(self) -> None:
        # SimpleTestCase fails on any query, so these never reach the database.
        cache = dispatch.DatabaseReplayCache(signing_key=self.key)
        bad_key: Any
        for bad_key in ("", None, b"key"):
            self.assertFalse(cache.consume(bad_key, NOW + 60, now=NOW))
        bad_time: Any
        for bad_time in (True, float(NOW + 60), None, NOW, NOW - 1):
            self.assertFalse(cache.consume("key", bad_time, now=NOW))
        for bad_time in (True, float(NOW), None):
            self.assertFalse(cache.consume("key", NOW + 60, now=bad_time))


@tag("integration")
class DatabaseReplayCacheTests(GoogleLoginTestCase):
    databases = {"default", "migrator"}

    def setUp(self) -> None:
        self.key = secrets.token_urlsafe(32)
        self.signed = dispatch.sign_dispatch(
            action="start",
            run_id=RUN,
            task_id="R0-011",
            spec_sha256="a" * 64,
            start_commit="b" * 40,
            execution_profile_id="p1",
            actor="operator:test",
            run_contract_sha256="c" * 64,
            signing_key=self.key,
        )

    def tearDown(self) -> None:
        Session.objects.all().delete()
        super().tearDown()

    @classmethod
    def tearDownClass(cls) -> None:
        connections["default"].close()
        super().tearDownClass()

    def verify(self, now: float | None = None) -> str:
        """Verify with a new cache instance, as another worker or a restarted one would."""
        try:
            dispatch.verify_dispatch(
                headers=self.signed.headers,
                body=self.signed.body,
                signing_key=self.key,
                expected_audience="worker-vm",
                replay_cache=dispatch.DatabaseReplayCache(signing_key=self.key),
                now=now,
            )
        except dispatch.DispatchRejected as exc:
            return exc.reason
        return "accepted"

    def test_replay_is_refused_after_a_restart(self) -> None:
        self.assertEqual(self.verify(), "accepted")
        connections["default"].close()
        self.assertEqual(self.verify(), "replayed_nonce")
        row = Session.objects.get(session_key__startswith="dn:")
        message = f"presence-dispatch-nonce-v1\ndefault:{self.signed.request.nonce}".encode()
        digest = hmac.new(self.key.encode(), message, "sha256").hexdigest()
        expected_deadline = f"{self.signed.request.expires_at + 15:020d}"
        self.assertEqual((row.session_key, row.session_data), (f"dn:{digest[:36]}", expected_deadline))
        self.assertEqual(row.expire_date, dispatch.NEVER_EXPIRES)
        self.assertEqual(Session.objects.get(session_key=row.session_key).get_decoded(), {})

    @override_settings(SOCIALACCOUNT_PROVIDERS=PROVIDERS)
    def test_uninvited_google_login_cannot_flush_a_nonce(self) -> None:
        cache.clear()  # rate-limit counters
        self.addCleanup(cache.clear)
        self.assertEqual(self.verify(), "accepted")
        row = Session.objects.filter(session_key__startswith="dn:").values().get()
        # The former unkeyed name, computable from the dispatch alone. Its row proves that the attack itself works.
        digest = hashlib.sha256(f"default:{self.signed.request.nonce}".encode()).hexdigest()
        guess = f"dn:{digest[:36]}"
        self.assertNotEqual(guess, row["session_key"])
        Session.objects.create(session_key=guess, session_data="", expire_date=row["expire_date"])
        attacker = Client()
        attacker.cookies[settings.SESSION_COOKIE_NAME] = guess
        _, response = self.google_callback(attacker, sub="sub-stranger", email="stranger@example.com")
        self.assertEqual((response.status_code, response.json()), (403, {"error": "sign_in_denied"}))
        self.assertFalse(Session.objects.filter(session_key=guess).exists())
        self.assertEqual(Session.objects.filter(session_key__startswith="dn:").values().get(), row)
        self.assertEqual(self.verify(), "replayed_nonce")

    def test_concurrent_workers_accept_once(self) -> None:
        barrier = threading.Barrier(2, timeout=10)
        create = QuerySet.create

        def simultaneous(queryset: Any, **kwargs: Any) -> Any:
            # Both transactions have looked for the high-water row and found nothing before either inserts it.
            if kwargs["session_key"].startswith("dh:"):
                barrier.wait()
            return create(queryset, **kwargs)

        def worker(wait: bool) -> str:
            try:
                if wait:
                    barrier.wait()
                return self.verify()
            finally:
                connections.close_all()

        def race(wait: bool) -> list[str]:
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(worker, wait) for _ in range(2)]
                return [f.result(timeout=20) for f in futures]

        with patch.object(QuerySet, "create", simultaneous):
            self.assertCountEqual(race(wait=False), ["accepted", "replayed_nonce"])
        self.assertEqual(Session.objects.filter(session_key__startswith="dn:").count(), 1)
        self.assertEqual(Session.objects.filter(session_key__startswith="dh:").count(), 1)
        # Later claims race for the existing row's lock instead.
        Session.objects.filter(session_key__startswith="dn:").delete()
        self.assertCountEqual(race(wait=True), ["accepted", "replayed_nonce"])

    def test_consume_refuses_to_join_a_transaction(self) -> None:
        cache = dispatch.DatabaseReplayCache(signing_key=self.key)
        now = int(time.time())
        outer: tuple[Any, ...] = (transaction.atomic, manual_transaction)
        calls: tuple[Any, ...] = (lambda: cache.consume("key", now + 60, now=now), cache.prune_expired)
        for begin in outer:
            for call in calls:
                context: AbstractContextManager[Any] = begin()
                with (
                    self.subTest(outer=begin.__name__),
                    context,
                    self.assertRaisesRegex(dispatch.DispatchConfigError, "replay_cache_requires_autocommit"),
                ):
                    call()
        self.assertFalse(Session.objects.exists())
        self.assertTrue(cache.consume("key", now + 60, now=now))

    def test_database_rollback_cannot_revive_evicted_nonce(self) -> None:
        now = self.signed.request.issued_at
        self.assertEqual(self.verify(now), "accepted")
        evicted = Session.objects.get(session_key__startswith="dn:").session_key
        cache = dispatch.DatabaseReplayCache(signing_key=self.key)
        self.assertTrue(cache.consume("later", now + 180, now=now + 90))
        self.assertFalse(Session.objects.filter(session_key=evicted).exists())
        self.assertEqual(self.verify(now + 10), "replayed_nonce")

        # Pruning without a claim moves the mark too, and the mark never moves back.
        self.assertEqual(cache.prune_expired(now=now + 200), 1)
        self.assertEqual(cache.prune_expired(now=now), 0)
        self.assertFalse(cache.consume("later", now + 180, now=now))
        self.assertFalse(cache.consume("boundary", now + 200, now=now))
        mark = Session.objects.get(session_key__startswith="dh:")
        self.assertEqual((mark.session_data, len(mark.session_key)), (str(now + 200), 39))
        # A verifier whose clock is merely behind still works.
        self.assertTrue(cache.consume("live", now + 201, now=now))
        # clearsessions must never delete nonce rows or the high-water mark, so rollback cannot revive them.
        call_command("clearsessions")
        self.assertTrue(Session.objects.filter(session_key=mark.session_key).exists())
        self.assertEqual(Session.objects.filter(session_key__startswith="dn:").count(), 1)
        self.assertFalse(cache.consume("live", now + 201, now=now))

    def test_clearsessions_cannot_revive_nonce_after_clock_rollback(self) -> None:
        now = self.signed.request.issued_at
        self.assertEqual(self.verify(now), "accepted")
        # Even after clearsessions runs, the nonce row stays until DatabaseReplayCache prunes it atomically.
        call_command("clearsessions")
        self.assertEqual(Session.objects.filter(session_key__startswith="dn:").count(), 1)
        self.assertEqual(self.verify(now), "replayed_nonce")

    def test_dispatch_expiring_during_lock_wait_is_refused(self) -> None:
        # Both whole-second and sub-second waits crossing real expires_at must fail (not +15s skew).
        now = self.signed.request.expires_at - 1
        with patch.object(dispatch, "time", Mock(monotonic=Mock(side_effect=[0.0, 2.0]))):
            self.assertEqual(self.verify(now), "replayed_nonce")
        with patch.object(dispatch, "time", Mock(monotonic=Mock(side_effect=[0.0, 0.2]))):
            self.assertEqual(self.verify(self.signed.request.expires_at - 0.1), "replayed_nonce")
        self.assertFalse(Session.objects.filter(session_key__startswith="dn:").exists())

    def test_claim_waits_for_a_concurrent_high_water_update(self) -> None:
        now = int(time.time())
        cache = dispatch.DatabaseReplayCache(signing_key=self.key)
        cache.prune_expired(now=now)

        def claim() -> bool:
            try:
                return cache.consume("late", now + 60, now=now)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                Session.objects.filter(session_key__startswith="dh:").update(session_data=str(now + 100))
                future = pool.submit(claim)
                with self.assertRaises(TimeoutError):
                    future.result(timeout=0.5)
            self.assertFalse(future.result(timeout=20))

    def test_expiry_is_checked_again_after_waiting_for_the_lock(self) -> None:
        now = int(time.time())
        cache = dispatch.DatabaseReplayCache(signing_key=self.key)
        with patch.object(dispatch, "time", Mock(monotonic=Mock(side_effect=[0.0, 60.0]))):
            self.assertFalse(cache.consume("slow", now + 60, now=now))
        self.assertFalse(Session.objects.filter(session_key__startswith="dn:").exists())

    def test_prune_removes_only_expired_nonces(self) -> None:
        cache = dispatch.DatabaseReplayCache(signing_key=self.key)
        now = int(time.time())
        self.assertTrue(cache.consume("expired", now + 1, now=now))
        self.assertTrue(cache.consume("live", now + 60, now=now))
        session = SessionStore()
        session["user"] = "kept"
        session.save()
        # These have expired too, so only the prefix protects them.
        past = timezone.now() - timedelta(hours=1)
        others = ["used" + "a" * 36, "b" * 32]
        for key in others:
            Session.objects.create(session_key=key, session_data="", expire_date=past)
        self.assertEqual(cache.prune_expired(now=now + 1), 1)
        self.assertFalse(cache.consume("live", now + 60, now=now + 1))
        self.assertEqual(SessionStore(session.session_key)["user"], "kept")
        self.assertEqual(Session.objects.filter(session_key__in=others).count(), 2)
        self.assertEqual(cache.prune_expired(), 0)
