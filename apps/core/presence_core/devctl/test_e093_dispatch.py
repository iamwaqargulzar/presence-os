"""E-093 regression tests for console mutations and controller-to-worker dispatch."""

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

import jwt
from allauth.socialaccount.models import SocialAccount
from django.conf import settings
from django.contrib.auth.signals import user_logged_in
from django.contrib.sessions.backends.db import SessionStore
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.db import connections, transaction
from django.db.models import QuerySet
from django.http import HttpRequest, HttpResponse
from django.test import Client, RequestFactory, SimpleTestCase, TransactionTestCase, override_settings, tag
from django.utils import timezone
from django.utils.crypto import salted_hmac

from presence_core.devctl import controller, dispatch, step_up, views
from presence_core.devctl.models import DevelopmentRun
from presence_core.identity.adapter import InvitationOnlyAdapter
from presence_core.identity.models import Person
from presence_core.identity.tests import CLIENT_ID, PROVIDERS, _FakeGoogle

NOW = 1_800_000_000
RUN = uuid.UUID("aaaaaaaa-bbbb-cccc-dddd-000000000001")
SUBMIT = {"task_id": "R0-011", "execution_profile_id": "p1"}
AUTH = step_up.AUTH_TIME_SESSION_KEY
PENDING = step_up.STEP_UP_PENDING_SESSION_KEY
GRANT = step_up.STEP_UP_GRANT_SESSION_KEY
TARGET = "devctl:task:R0-011"
DIGEST = step_up.action_contract_sha256("submit", **SUBMIT)
CONFIRM = step_up.expected_confirmation("submit", **SUBMIT)
ROOT = "/api/dev/runs"
REAUTH_URL = step_up.STEP_UP_REAUTH_URL


def tombstone_key(grant_id: str) -> str:
    return "used" + salted_hmac("presence.devctl.step_up.tombstone", grant_id, algorithm="sha256").hexdigest()[:36]


class GoogleLoginTestCase(TransactionTestCase):
    def google_callback(
        self, client: Client, url: str = "/accounts/google/login/", **extra_claims: Any
    ) -> tuple[dict[str, list[str]], Any]:
        """Run the real allauth views. Return the query sent to Google and the callback response."""
        start = client.post(url, {"process": "login"})
        self.assertEqual(start.status_code, 302)
        self.assertTrue(start["Location"].startswith("https://accounts.google.com/"))
        query = parse_qs(urlparse(start["Location"]).query)
        state = query["state"][0]
        now = int(time.time())
        claims = {
            "iss": "https://accounts.google.com",
            "aud": CLIENT_ID,
            "iat": now,
            "exp": now + 300,
            "sub": "sub-operator",
            "email": "operator@example.com",
            "email_verified": True,
            **extra_claims,
        }
        fake = _FakeGoogle(jwt.encode(claims, secrets.token_bytes(32), algorithm="HS256"))
        with patch.object(InvitationOnlyAdapter, "get_requests_session", return_value=fake):
            response = client.get("/accounts/google/login/callback/", {"code": "test-code", "state": state})
        self.assertTrue(fake.urls)
        return query, response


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

    def issue(self, **changes: Any) -> None:
        self.request.session = SessionStore()
        pending = step_up.begin_step_up(
            self.request, user_id=1, action="submit", target=TARGET, contract_sha256=DIGEST, now=NOW
        )
        self.assertNotIn(GRANT, self.request.session)
        pending.update(changes)
        with patch.object(time, "time", return_value=NOW):
            step_up.record_auth_time(None, self.request, Mock(pk=1))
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
            {"user_id": "2"},
            {"action": "read"},
            {"target": " "},
            {"contract_sha256": "F" * 64},
        ):
            with self.subTest(changes=changes):
                self.issue(**changes)
                self.assert_denied("grant_missing")
        for created in (NOW - 120, NOW + 30):
            self.issue(created_at=created)
            self.assertEqual(self.check()["expires_at"], NOW + 120)
            step_up.record_auth_time(None, self.request, Mock(pk=1))
            self.assert_denied("grant_missing")

    def test_provider_login_needs_a_fresh_auth_time(self) -> None:
        def callback(extra_data: object) -> None:
            self.audit.reset_mock()
            self.request.session = SessionStore()
            step_up.begin_step_up(
                self.request, user_id=1, action="submit", target=TARGET, contract_sha256=DIGEST, now=NOW - 60
            )
            with patch.object(time, "time", return_value=NOW):
                step_up.record_auth_time(
                    None, self.request, Mock(pk=1), sociallogin=Mock(account=Mock(extra_data=extra_data))
                )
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
        contract: dict[str, Any] = {"action": "submit", **SUBMIT, "allowed_paths": [], "gate_policy_id": "r0-default"}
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
        step_up.begin_step_up(
            request,
            user_id=self.operator.pk,
            action=action,
            target=target,
            contract_sha256=step_up.action_contract_sha256(action, run_id=RUN, **fields),
        )
        step_up.record_auth_time(None, request, self.operator)
        if stale:
            request.session[GRANT]["issued_at"] -= 121
            request.session[GRANT]["expires_at"] -= 121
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

    def test_contract_changes_fail_even_with_new_confirmation(self) -> None:
        for changes in (
            {"allowed_paths": ["src/*"]},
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
        step_up.begin_step_up(request, user_id=self.operator.pk, action="submit", target=TARGET, contract_sha256=DIGEST)
        step_up.record_auth_time(None, request, self.operator)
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
@override_settings(PRESENCE_STEP_UP_MAX_AGE_SECONDS=120)
class StepUpLedgerTests(GoogleLoginTestCase):
    databases = {"default", "migrator"}

    def setUp(self) -> None:
        self.operator = Person(is_operator=True)
        self.operator.set_unusable_password()
        self.operator.save()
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
        self.assertEqual(response.json()["reauth_url"], REAUTH_URL)
        self.assertNotIn(GRANT, self.client.session)
        confirm: str = response.json()["confirm"]
        return confirm

    def google_login(self, url: str = "/accounts/google/login/", **extra_claims: Any) -> dict[str, list[str]]:
        """Sign in through the real allauth views and return the query sent to Google."""
        query, response = self.google_callback(self.client, url, **extra_claims)
        self.assertEqual(response.status_code, 302)
        return query

    def sign_in_with_google(self) -> None:
        cache.clear()
        self.addCleanup(cache.clear)
        SocialAccount.objects.create(user=self.operator, provider="google", uid="sub-operator")
        self.client = Client()
        self.google_login()

    def assert_reauthentication_denied(self, decision: str, url: str = REAUTH_URL, **claims: Any) -> None:
        body = SUBMIT | {"confirm": self.begin()}
        self.google_login(url, **claims)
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

    @override_settings(SOCIALACCOUNT_PROVIDERS=PROVIDERS)
    def test_reauthentication_without_a_fresh_auth_time_is_refused(self) -> None:
        self.sign_in_with_google()
        now = int(time.time())
        self.assert_reauthentication_denied("missing_oidc_auth_time")
        self.assert_reauthentication_denied("invalid_oidc_auth_time", auth_time=str(now))
        # The browser dropped prompt and max_age, so Google reused its existing session.
        self.assert_reauthentication_denied("stale_oidc_auth_time", "/accounts/google/login/", auth_time=now - 60)
        self.assert_reauthentication_denied("future_oidc_auth_time", auth_time=now + 60)

    @override_settings(SOCIALACCOUNT_PROVIDERS=PROVIDERS)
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
        self.google_login(REAUTH_URL, auth_time=int(time.time()))
        self.assertIn(GRANT, self.client.session)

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
            query = self.google_login(REAUTH_URL, auth_time=auth_time)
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
        self.client.force_login(self.operator)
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
        self.client.force_login(self.operator)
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
                self.client.force_login(self.operator)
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
        run = DevelopmentRun(
            id=RUN, task_id="R0-011", execution_profile_id="π", spec_sha256="b" * 64, start_commit="e" * 40
        )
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
        cache.consume.assert_called_once_with(f"default:{self.envelope.request.nonce}", expires_at=NOW + 75, now=NOW)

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
        run = DevelopmentRun(
            id=RUN,
            task_id="R0-011",
            execution_profile_id="p1",
            spec_sha256="a" * 64,
            start_commit="b" * 40,
            profile_revision=1,
            pins={"credential_class": "SUBSCRIPTION"},
            gate_policy_id="r0-default",
            gate_policy_revision=2,
            allowed_paths=["src/*"],
            allowed_tools=["read"],
            network="provider-only",
            limits={"tokens": 10},
        )
        executor = Mock()
        worker = dispatch.SignedWorkerAdapter(
            executor, expected_audience="worker-vm", replay_cache=self.cache, signing_key=self.key
        )

        def sign(action: dispatch.Action, audience: str = "worker-vm") -> dispatch.SignedDispatch:
            return dispatch.dispatch_from_run(
                run, action=action, actor="operator:test", signing_key=self.key, audience=audience
            )

        for action in ("start", "resume", "cancel"):
            method = getattr(worker, action)
            with self.assertRaisesRegex(dispatch.DispatchRejected, "signed_dispatch_required"):
                method(run)
            with self.assertRaisesRegex(dispatch.DispatchRejected, "audience_mismatch"):
                method(run, sign(action, "another-worker"))
            # Misrouting must leave this same envelope usable by the correct method and run.
            signed = sign(action)
            wrong_method = worker.cancel if action == "start" else worker.start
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
                with (
                    patch.object(run, name, value, create=name == "sandbox_profile_id"),
                    self.assertRaisesRegex(dispatch.DispatchRejected, "run_contract_mismatch"),
                ):
                    method(run, signed)
            self.assertFalse(executor.mock_calls)
            method(run, signed)
            with self.assertRaisesRegex(dispatch.DispatchRejected, "replayed_nonce"):
                method(run, signed)
            getattr(executor, action).assert_called_once_with(run)
            executor.reset_mock()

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

    def verify(self) -> str:
        """Verify with a new cache instance, as another worker or a restarted one would."""
        try:
            dispatch.verify_dispatch(
                headers=self.signed.headers,
                body=self.signed.body,
                signing_key=self.key,
                expected_audience="worker-vm",
                replay_cache=dispatch.DatabaseReplayCache(signing_key=self.key),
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
        self.assertEqual((row.session_key, row.session_data), (f"dn:{digest[:36]}", ""))
        self.assertEqual(row.expire_date, datetime.fromtimestamp(self.signed.request.expires_at + 15, tz=UTC))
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
            # Both transactions have looked for the nonce and found nothing before either inserts it.
            barrier.wait()
            return create(queryset, **kwargs)

        def worker() -> str:
            try:
                return self.verify()
            finally:
                connections.close_all()

        with patch.object(QuerySet, "create", simultaneous), ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(worker) for _ in range(2)]
            self.assertCountEqual([f.result(timeout=20) for f in futures], ["accepted", "replayed_nonce"])
        self.assertEqual(Session.objects.filter(session_key__startswith="dn:").count(), 1)

    def test_consume_refuses_to_join_a_transaction(self) -> None:
        with transaction.atomic(), self.assertRaisesRegex(RuntimeError, "durable"):
            dispatch.DatabaseReplayCache(signing_key=self.key).consume("key", NOW + 60, now=NOW)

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
