"""R0-004 identity kernel tests. Google is never called: its token endpoint is replaced by a fake session."""

import json
import time
from datetime import timedelta
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse
from uuid import UUID, uuid4

import jwt
from allauth.socialaccount.models import SocialAccount
from allauth.usersessions.models import UserSession
from django.contrib.auth import authenticate
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import DatabaseError, IntegrityError, connections, transaction
from django.test import Client, RequestFactory, SimpleTestCase, override_settings, tag
from django.utils import timezone

from presence_core.identity.adapter import InvitationOnlyAdapter
from presence_core.identity.backends import GoogleOnlyBackend
from presence_core.identity.middleware import ActingContextMiddleware
from presence_core.identity.models import (
    TENANT_TRANSITIONS,
    Invitation,
    InvitedEmail,
    Membership,
    Person,
    Profile,
    ProfileKind,
    Role,
    Tenant,
    TenantState,
)
from presence_core.identity.services import accept_invitations, create_tenant, has_pending_invitation, memberships_of
from presence_core.identity.services import invite as create_invitation
from presence_core.identity.signals import ACTING_SESSION_KEY, SESSION_EPOCH_KEY
from presence_core.observability import REDACTED
from presence_core.rls_testing import TENANT_A, TENANT_B, TenantIsolationTestCase
from presence_core.tenancy import tenant_context, unprotected_tenant_tables

CLIENT_ID = "test-client.apps.googleusercontent.com"
PROVIDERS = {
    "google": {
        "APPS": [{"client_id": CLIENT_ID, "secret": "test-secret-placeholder"}],
        "SCOPE": ["openid", "email", "profile"],
        "OAUTH_PKCE_ENABLED": True,
    }
}
IDENTITY_TABLES = (
    "presence_identity_person",
    "presence_identity_tenant",
    "presence_identity_invitedemail",
    "django_session",
    "audit.tenant_event",
    "audit.platform_event",
)


class LifecycleTests(SimpleTestCase):
    def test_base_states_and_transitions(self) -> None:
        self.assertEqual(
            set(TenantState.values),
            {"PROVISIONING", "ACTIVE", "PAUSED", "OFFBOARDING", "CLOSED", "DELETION_PENDING", "DELETED"},
        )
        self.assertEqual(set(TENANT_TRANSITIONS), set(TenantState.values))
        tenant = Tenant(name="t")
        tenant.transition(TenantState.ACTIVE)
        self.assertEqual((tenant.state, tenant.version), (TenantState.ACTIVE, 2))
        for bad in (TenantState.DELETED, TenantState.PROVISIONING, TenantState.ACTIVE):
            with self.subTest(bad), self.assertRaises(ValidationError):
                tenant.transition(bad)
        self.assertEqual(TENANT_TRANSITIONS[TenantState.DELETED], frozenset())

    def test_no_password_can_be_set_or_checked(self) -> None:
        with self.assertRaises(ValueError):
            Person().set_password("anything")
        self.assertIsNone(GoogleOnlyBackend().authenticate(None, username="x", password="y"))  # type: ignore[func-returns-value]
        self.assertIsNone(authenticate(None, username="x", password="y"))


class ActingContextResolutionTests(SimpleTestCase):
    """The acting profile comes from current memberships only: the session choice if still valid, else the first."""

    def resolve(
        self, memberships: list[Membership], chosen: str | None, operator: bool = False, epoch: int | None = 1
    ) -> Any:
        request = RequestFactory().get("/")
        request.user = Person(id=uuid4(), is_operator=operator)  # session_epoch 1
        stored = {ACTING_SESSION_KEY: chosen, SESSION_EPOCH_KEY: epoch}
        request.session = {k: v for k, v in stored.items() if v is not None}  # type: ignore[assignment]
        seen = {}

        def view(req: Any) -> Any:
            seen["acting"] = req.acting
            return None

        with (
            patch("presence_core.identity.middleware.memberships_of", return_value=memberships),
            patch("presence_core.identity.middleware.logout") as logout,
        ):
            ActingContextMiddleware(view)(request)
        return seen["acting"], logout.called

    def membership(self) -> Membership:
        return Membership(id=uuid4(), tenant_id=uuid4(), profile_id=uuid4(), person_id=uuid4(), role=Role.MEMBER)

    def test_resolution(self) -> None:
        first, second = self.membership(), self.membership()
        self.assertEqual(self.resolve([first, second], None)[0].membership_id, first.id)
        self.assertEqual(self.resolve([first, second], str(second.id))[0].membership_id, second.id)
        self.assertEqual(self.resolve([first, second], str(uuid4()))[0].membership_id, first.id)
        self.assertEqual(self.resolve([], None), (None, True))  # no access: signed out
        self.assertEqual(self.resolve([], None, operator=True), (None, False))  # operator, no tenant authority

    def test_missing_or_stale_epoch_signs_out_whatever_access_is_left(self) -> None:
        member = self.membership()
        for epoch in (None, 0, 2):
            for operator in (False, True):
                with self.subTest(epoch=epoch, operator=operator):
                    self.assertEqual(self.resolve([member], str(member.id), operator, epoch), (None, True))


class _FakeResponse:
    status_code = 200

    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload, self.text = payload, json.dumps(payload)
        self.content, self.headers = self.text.encode(), {"content-type": "application/json"}

    def json(self) -> dict[str, Any]:
        return self.payload

    def raise_for_status(self) -> None:
        return None


class _FakeGoogle:
    """Stands in for requests.Session: answers the token exchange with an ID token, records every URL."""

    def __init__(self, id_token: str) -> None:
        self.id_token = id_token
        self.urls: list[str] = []

    def __enter__(self) -> _FakeGoogle:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def request(self, method: str, url: str, **kwargs: Any) -> _FakeResponse:
        self.urls.append(url)
        return _FakeResponse(
            {"access_token": "fake", "token_type": "Bearer", "expires_in": 60, "id_token": self.id_token}
        )

    def get(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.urls.append(url)
        return _FakeResponse({})


@tag("integration")
@override_settings(SOCIALACCOUNT_PROVIDERS=PROVIDERS)
class IdentityTestCase(TenantIsolationTestCase):
    tenant_tables = IDENTITY_TABLES

    def setUp(self) -> None:
        cache.clear()  # rate-limit counters
        # Earlier test modules (e.g. ai registry sync) leave platform audit rows behind; start each test clean.
        with transaction.atomic(using="migrator"), connections["migrator"].cursor() as cursor:
            for table in ("audit.tenant_event", "audit.platform_event"):
                cursor.execute(f"ALTER TABLE {table} DISABLE TRIGGER USER")
                cursor.execute(f"TRUNCATE {table} CASCADE")
                cursor.execute(f"ALTER TABLE {table} ENABLE TRIGGER USER")

    def google_login(self, client: Client, sub: str, email: str, verified: bool = True, process: str = "login") -> Any:
        start = client.post("/accounts/google/login/", {"process": process})
        self.assertEqual(start.status_code, 302)
        state = parse_qs(urlparse(start["Location"]).query)["state"][0]
        now = int(time.time())
        claims = {
            "iss": "https://accounts.google.com",
            "aud": CLIENT_ID,
            "iat": now,
            "exp": now + 300,
            "sub": sub,
            "email": email,
            "email_verified": verified,
            "given_name": "Test",
            "family_name": sub,
            "picture": "",
        }
        fake = _FakeGoogle(jwt.encode(claims, "unit-test-signing-key-not-a-secret!", algorithm="HS256"))
        with patch.object(InvitationOnlyAdapter, "get_requests_session", return_value=fake):
            response = client.get("/accounts/google/login/callback/", {"code": "test-code", "state": state})
        self.assertTrue(fake.urls and all(url.startswith("https://oauth2.googleapis.com") for url in fake.urls))
        return response

    def signed_in(self, sub: str, email: str) -> Client:
        client = Client()
        self.assertEqual(self.google_login(client, sub, email).status_code, 302)
        self.assertEqual(client.get("/api/me").status_code, 200)
        return client

    def tenant_events(self, tenant_id: UUID) -> list[dict[str, Any]]:
        """The tenant's audit rows, oldest first, as the runtime role reads them under RLS."""
        with tenant_context(tenant_id):
            return self._events("audit.tenant_event", "default")

    def platform_events(self) -> list[dict[str, Any]]:
        """Audit rows without a tenant, oldest first; the runtime role may only insert them, so the owner reads."""
        return self._events("audit.platform_event", "migrator")

    def _events(self, table: str, using: str) -> list[dict[str, Any]]:
        with connections[using].cursor() as cursor:
            cursor.execute(f"SELECT * FROM {table} ORDER BY occurred_at")
            names = [c.name for c in cursor.description]
            rows = [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]
        return [{**row, "detail": json.loads(row["detail"])} for row in rows]  # Django reads jsonb as text

    def actions(self, events: list[dict[str, Any]]) -> list[tuple[str, str]]:
        return [(event["action"], event["result"]) for event in events]

    def invite(self, manager: Client, email: str, role: str) -> str:
        """Invite `email` and return the invitation's revoke URL."""
        response = manager.post("/api/invitations", {"email": email, "role": role}, "application/json")
        self.assertEqual(response.status_code, 201)
        return f"/api/invitations/{response.json()['invitation_id']}/revoke"

    def person(self, sub: str) -> Person:
        person: Person = SocialAccount.objects.get(uid=sub).user
        return person


class GoogleSignInTests(IdentityTestCase):
    def test_invited_sign_in_joins_the_profile(self) -> None:
        tenant, profile, _ = create_tenant(
            name="Acme", kind=ProfileKind.COMPANY, owner_email="Owner@Example.com", actor="t"
        )
        client = self.signed_in("sub-owner", "owner@example.com")
        self.assertEqual(
            self.actions(self.tenant_events(tenant.tenant_id)),
            [("tenant.created", "success"), ("membership.changed", "success"), ("auth.login", "success")],
        )
        self.assertEqual(self.platform_events(), [])
        context = client.get("/api/context").json()["acting"]
        self.assertEqual((context["tenant_id"], context["profile_id"]), (str(tenant.tenant_id), str(profile.id)))
        self.assertEqual(context["role"], Role.OWNER)
        person = self.person("sub-owner")
        self.assertEqual(
            (person.email, person.is_operator, person.has_usable_password()), ("owner@example.com", False, False)
        )
        client.post("/accounts/logout/")
        self.assertEqual(self.actions(self.platform_events()), [("auth.logout", "success")])
        self.assertEqual(client.get("/api/me").status_code, 401)

    def assert_denied_leaves_nothing(self, response: Any) -> None:
        """Nothing but the audit row of the denial."""
        self.assertEqual(response.status_code, 403)
        (event,) = self.platform_events()
        self.assertEqual(
            (event["action"], event["result"], event["actor"], event["detail"]),
            ("auth.login_failed", "denied", "anonymous", {"reason": "not_invited"}),
        )
        self.assertEqual(Person.objects.count(), 0)
        self.assertEqual(SocialAccount.objects.count(), 0)
        self.assertEqual(Session.objects.count(), 0)
        with connections["migrator"].cursor() as cursor:
            cursor.execute("SELECT count(*) FROM account_emailaddress")
            self.assertEqual(cursor.fetchone()[0], 0)

    def test_uninvited_account_creates_nothing(self) -> None:
        create_tenant(name="Acme", kind=ProfileKind.COMPANY, owner_email="owner@example.com", actor="t")
        self.assert_denied_leaves_nothing(self.google_login(Client(), "sub-stranger", "stranger@example.com"))

    def test_unverified_email_is_not_an_invitation_match(self) -> None:
        create_tenant(name="Acme", kind=ProfileKind.COMPANY, owner_email="owner@example.com", actor="t")
        self.assert_denied_leaves_nothing(self.google_login(Client(), "sub-x", "owner@example.com", verified=False))

    def test_recycled_email_on_new_google_account_inherits_nothing(self) -> None:
        create_tenant(name="Acme", kind=ProfileKind.COMPANY, owner_email="owner@example.com", actor="t")
        self.signed_in("sub-original", "owner@example.com")
        response = self.google_login(Client(), "sub-new-account", "owner@example.com")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(list(Person.objects.values_list("pk", flat=True)), [self.person("sub-original").pk])

    def test_returning_person_picks_up_new_invitations(self) -> None:
        create_tenant(name="One", kind=ProfileKind.COMPANY, owner_email="owner@example.com", actor="t")
        self.signed_in("sub-owner", "owner@example.com")
        create_tenant(name="Two", kind=ProfileKind.COMPANY, owner_email="owner@example.com", actor="t")
        client = self.signed_in("sub-owner", "owner@example.com")
        self.assertEqual([p["tenant_name"] for p in client.get("/api/profiles").json()["profiles"]], ["One", "Two"])

    @override_settings(ACCOUNT_RATE_LIMITS={"login": "2/m/ip"})
    def test_sign_in_is_rate_limited(self) -> None:
        create_tenant(name="Acme", kind=ProfileKind.COMPANY, owner_email="owner@example.com", actor="t")
        self.assertEqual(self.google_login(Client(), "s1", "nobody@example.com").status_code, 403)
        self.assertEqual(self.google_login(Client(), "s2", "nobody@example.com").status_code, 403)
        self.assertEqual(self.google_login(Client(), "sub-owner", "owner@example.com").status_code, 429)

    def test_callback_with_forged_state_is_refused(self) -> None:
        create_tenant(name="Acme", kind=ProfileKind.COMPANY, owner_email="owner@example.com", actor="t")
        client = Client()
        client.post("/accounts/google/login/")
        response = client.get("/accounts/google/login/callback/", {"code": "c", "state": "forged"})
        self.assertNotEqual(response.status_code, 302)
        self.assertEqual(self.actions(self.platform_events()), [("auth.login_failed", "failure")])
        self.assertEqual(Person.objects.count(), 0)

    def test_connect_cannot_link_a_second_google_account(self) -> None:
        create_tenant(name="Acme", kind=ProfileKind.COMPANY, owner_email="owner@example.com", actor="t")
        create_tenant(name="Other", kind=ProfileKind.COMPANY, owner_email="second@example.com", actor="t")
        client = self.signed_in("sub-owner", "owner@example.com")
        response = self.google_login(client, "sub-second", "second@example.com", process="connect")
        self.assertEqual(response.status_code, 403)
        (event,) = self.platform_events()
        self.assertEqual((event["action"], event["result"]), ("auth.login_failed", "denied"))
        self.assertEqual(event["detail"], {"reason": "connect_disabled"})
        self.assertEqual(list(SocialAccount.objects.values_list("uid", flat=True)), ["sub-owner"])
        self.assertTrue(has_pending_invitation("second@example.com"))  # the second invitation was not taken
        self.assertEqual(Client().get("/accounts/3rdparty/").status_code, 404)  # no connections page at all
        self.assertEqual(Client().get("/accounts/3rdparty/signup/").status_code, 404)

    def test_person_lists_and_ends_other_sessions(self) -> None:
        create_tenant(name="Acme", kind=ProfileKind.COMPANY, owner_email="owner@example.com", actor="t")
        laptop = self.signed_in("sub-owner", "owner@example.com")
        phone = self.signed_in("sub-owner", "owner@example.com")
        self.assertEqual(laptop.get("/accounts/sessions/").status_code, 200)
        self.assertEqual(laptop.post("/accounts/sessions/").status_code, 302)  # end every other session
        self.assertEqual(phone.get("/api/me").status_code, 401)
        self.assertEqual(laptop.get("/api/me").status_code, 200)

    def test_expired_invitation_is_refused(self) -> None:
        _, _, invitation = create_tenant(
            name="Acme", kind=ProfileKind.COMPANY, owner_email="owner@example.com", actor="t"
        )
        self.assertGreater(invitation.expires_at, timezone.now() + timedelta(days=6))
        with tenant_context(invitation.tenant_id):
            Invitation.objects.filter(pk=invitation.pk).update(expires_at=timezone.now())
        self.assert_denied_leaves_nothing(self.google_login(Client(), "sub-owner", "owner@example.com"))
        self.assertFalse(InvitedEmail.objects.exists())  # the expired pointer is gone

    def test_invitation_revoked_during_sign_in_leaves_nothing(self) -> None:
        # pre_social_login saw an invitation, but it is gone by save_user: the new person is rolled back.
        with patch("presence_core.identity.adapter.has_pending_invitation", return_value=True):
            response = self.google_login(Client(), "sub-late", "late@example.com")
        self.assert_denied_leaves_nothing(response)

    def test_provider_error_text_is_not_audited(self) -> None:
        request = RequestFactory().get("/accounts/google/login/callback/")
        adapter = InvitationOnlyAdapter()
        text = "<script>secret text from provider"
        for error in ("cancelled", text):
            adapter.on_authentication_error(request, None, error=error, exception=ValueError(text))
        events = self.platform_events()
        self.assertEqual(self.actions(events), [("auth.login_failed", "failure")] * 2)
        self.assertEqual([event["detail"] for event in events], [{"error": "cancelled"}, {"error": "other"}])
        self.assertNotIn("from provider", json.dumps(events, default=str))


class IdentityAuditTests(IdentityTestCase):
    def test_every_event_is_stored_without_secrets(self) -> None:
        tenant, profile, invitation = create_tenant(
            name="Acme", kind=ProfileKind.COMPANY, owner_email="owner@example.com", actor="service:tests"
        )
        client = self.signed_in("sub-owner", "owner@example.com")
        session_key = client.session.session_key
        self.google_login(Client(), "sub-stranger", "stranger@example.com")
        own_id = client.get("/api/context").json()["acting"]["membership_id"]
        for membership_id in (own_id, str(uuid4())):
            client.post("/api/context/switch", {"membership_id": membership_id}, "application/json")
        client.post("/accounts/logout/")

        me, profile_id = f"user:{self.person('sub-owner').pk}", str(profile.id)
        in_tenant, platform = self.tenant_events(tenant.tenant_id), self.platform_events()
        joined = {
            "change": "joined",
            "invitation_id": str(invitation.id),
            "membership_id": own_id,
            "role": "OWNER",
        }
        self.assertEqual(
            [(e["action"], e["result"], e["actor"], e["profile_id"], e["detail"]) for e in in_tenant],
            [
                ("tenant.created", "success", "service:tests", profile_id, {}),
                ("membership.changed", "success", me, profile_id, joined),
                ("auth.login", "success", me, profile_id, {}),
                ("auth.profile_switch", "success", me, profile_id, {}),
            ],
        )
        self.assertEqual(
            [(e["action"], e["result"], e["actor"], e["detail"]) for e in platform],
            [
                ("auth.login_failed", "denied", "anonymous", {"reason": "not_invited"}),
                ("auth.profile_switch", "denied", me, {}),
                ("auth.logout", "success", me, {}),
            ],
        )
        stored = json.dumps([in_tenant, platform], default=str)
        # REDACTED: the events themselves carry nothing sensitive, so redaction had nothing to do.
        for leak in ("@example.com", "sub-owner", "Acme", "test-code", "test-secret", str(session_key), REDACTED):
            with self.subTest(leak):
                self.assertNotIn(leak, stored)

    def test_failed_audit_write_rolls_the_change_back(self) -> None:
        tenant, _, _ = create_tenant(
            name="Acme", kind=ProfileKind.COMPANY, owner_email="owner@example.com", actor="service:tests"
        )
        owner = self.signed_in("sub-owner", "owner@example.com")
        revoke_url = self.invite(owner, "member@example.com", "MEMBER")
        member = self.signed_in("sub-member", "member@example.com")
        membership_id = member.get("/api/context").json()["acting"]["membership_id"]
        before = self.tenant_events(tenant.tenant_id)
        requests: tuple[tuple[str, dict[str, Any]], ...] = (
            ("/api/invitations", {"email": "new@example.com", "role": "MEMBER"}),
            (revoke_url, {"version": 2}),
            (f"/api/memberships/{membership_id}/remove", {"version": 1}),
            ("/accounts/logout/", {}),
        )

        with patch("presence_core.identity.audit.append_audit", side_effect=DatabaseError("audit unavailable")):
            with (
                self.subTest("create_tenant"),
                patch("presence_core.identity.services.uuid4", return_value=TENANT_A),
                self.assertRaises(DatabaseError),
            ):
                create_tenant(name="New", kind=ProfileKind.COMPANY, owner_email="new@example.com", actor="t")
            for url, body in requests:
                with self.subTest(url), self.assertRaises(DatabaseError):
                    owner.post(url, body, "application/json")

        with tenant_context(TENANT_A):
            self.assertFalse(Tenant.objects.exists())
        self.assertFalse(InvitedEmail.objects.filter(email="new@example.com").exists())
        with tenant_context(tenant.tenant_id):
            self.assertFalse(Invitation.objects.filter(email="new@example.com").exists())
            self.assertFalse(Invitation.objects.exclude(revoked_at=None).exists())
            self.assertTrue(Membership.objects.filter(pk=membership_id).exists())
        self.assertEqual(member.get("/api/me").status_code, 200)  # their sessions were not ended either
        self.assertEqual(owner.get("/api/me").status_code, 200)
        self.assertEqual(self.tenant_events(tenant.tenant_id), before)

    def test_session_change_and_its_audit_row_commit_together(self) -> None:
        for name in ("One", "Two"):
            create_tenant(name=name, kind=ProfileKind.COMPANY, owner_email="me@example.com", actor="service:tests")
        client = self.signed_in("sub-me", "me@example.com")
        first, second = client.get("/api/profiles").json()["profiles"]
        audit = "presence_core.identity.audit.append_audit"
        save = "django.contrib.sessions.backends.db.SessionStore.save"
        for failing in (audit, save):
            with (
                self.subTest(failing),
                patch(failing, side_effect=DatabaseError("unavailable")),
                self.assertRaises(DatabaseError),
            ):
                client.post("/api/context/switch", {"membership_id": second["membership_id"]}, "application/json")
        self.assertEqual(client.get("/api/context").json()["acting"]["membership_id"], first["membership_id"])
        switched = self.actions(self.tenant_events(UUID(second["tenant_id"])))
        self.assertNotIn(("auth.profile_switch", "success"), switched)

        with patch(audit, side_effect=DatabaseError("unavailable")), self.assertRaises(DatabaseError):
            self.google_login(Client(), "sub-me", "me@example.com")
        signed_in = [s for s in Session.objects.all() if SESSION_EPOCH_KEY in s.get_decoded()]
        self.assertEqual([s.session_key for s in signed_in], [client.session.session_key])


class PasswordLoginDisabledTests(IdentityTestCase):
    def test_no_password_endpoint_exists(self) -> None:
        client = Client()
        for path in (
            "/accounts/signup/",
            "/accounts/password/change/",
            "/accounts/password/set/",
            "/accounts/password/reset/",
            "/accounts/email/",
            "/accounts/login/code/confirm/",
            "/accounts/reauthenticate/",
        ):
            with self.subTest(path):
                self.assertEqual(client.get(path).status_code, 404)
                self.assertEqual(client.post(path, {"password": "x"}).status_code, 404)

    def test_login_form_does_not_accept_a_password(self) -> None:
        create_tenant(name="Acme", kind=ProfileKind.COMPANY, owner_email="owner@example.com", actor="t")
        self.signed_in("sub-owner", "owner@example.com")
        client = Client()
        client.post("/accounts/login/", {"login": "owner@example.com", "password": "guess"})
        self.assertEqual(client.get("/api/me").status_code, 401)

    def test_database_refuses_a_usable_password(self) -> None:
        create_tenant(name="Acme", kind=ProfileKind.COMPANY, owner_email="owner@example.com", actor="t")
        self.signed_in("sub-owner", "owner@example.com")
        with self.assertRaises(IntegrityError):
            Person.objects.update(password="md5$salt$0123456789abcdef")


class ProfileSwitchTests(IdentityTestCase):
    def test_switch_needs_own_membership(self) -> None:
        create_tenant(name="One", kind=ProfileKind.COMPANY, owner_email="me@example.com", actor="t")
        create_tenant(name="Two", kind=ProfileKind.INDIVIDUAL, owner_email="me@example.com", actor="t")
        create_tenant(name="Other", kind=ProfileKind.COMPANY, owner_email="other@example.com", actor="t")
        client = self.signed_in("sub-me", "me@example.com")
        other = self.signed_in("sub-other", "other@example.com")
        mine = client.get("/api/profiles").json()["profiles"]
        self.assertEqual([p["tenant_name"] for p in mine], ["One", "Two"])  # a person sees only their memberships
        self.assertEqual([p["acting"] for p in mine], [True, False])  # deterministic default: the oldest
        response = client.post("/api/context/switch", {"membership_id": mine[1]["membership_id"]}, "application/json")
        self.assertEqual(response.status_code, 200)
        event = self.tenant_events(UUID(mine[1]["tenant_id"]))[-1]  # recorded in the tenant switched to
        self.assertEqual((event["action"], event["result"]), ("auth.profile_switch", "success"))
        self.assertEqual(event["profile_id"], mine[1]["profile_id"])
        self.assertEqual(client.get("/api/context").json()["acting"]["membership_id"], mine[1]["membership_id"])

        foreign = other.get("/api/profiles").json()["profiles"][0]["membership_id"]
        for target in (foreign, str(uuid4()), "not-a-uuid"):
            with self.subTest(target):
                response = client.post("/api/context/switch", {"membership_id": target}, "application/json")
                self.assertEqual(response.status_code, 403)
        self.assertEqual(self.actions(self.platform_events()), [("auth.profile_switch", "denied")] * 3)
        self.assertEqual(client.get("/api/context").json()["acting"]["membership_id"], mine[1]["membership_id"])


class MembershipChangeTests(IdentityTestCase):
    def test_removal_and_revocation_take_effect_on_next_request(self) -> None:
        tenant, _, _ = create_tenant(name="Acme", kind=ProfileKind.COMPANY, owner_email="owner@example.com", actor="t")
        owner = self.signed_in("sub-owner", "owner@example.com")
        invite = owner.post("/api/invitations", {"email": "Member@Example.com", "role": "MEMBER"}, "application/json")
        self.assertEqual(invite.status_code, 201)
        member = self.signed_in("sub-member", "member@example.com")
        membership_id = member.get("/api/context").json()["acting"]["membership_id"]
        member_view = member.get("/api/profiles").json()["profiles"]
        self.assertEqual(len(member_view), 1)

        # Optimistic concurrency: a stale version is refused.
        url = f"/api/memberships/{membership_id}/remove"
        self.assertEqual(owner.post(url, {"version": 7}, "application/json").status_code, 409)
        self.assertEqual(owner.post(url, {}, "application/json").status_code, 400)
        removed = owner.post(url, {"version": 1}, "application/json")
        self.assertEqual((removed.status_code, removed.json()), (200, {"removed": True}))
        event = self.tenant_events(tenant.tenant_id)[-1]
        self.assertEqual((event["action"], event["result"]), ("membership.changed", "success"))
        self.assertEqual(
            event["detail"],
            {
                "change": "removed",
                "membership_id": membership_id,
                "role": "MEMBER",
                "membership_removed": True,
                "logins_invalidated": True,
            },
        )
        self.assertEqual(member.get("/api/me").status_code, 401)  # signed out on the very next request

        revoked = owner.post("/api/invitations", {"email": "late@example.com", "role": "MEMBER"}, "application/json")
        revoke_url = f"/api/invitations/{revoked.json()['invitation_id']}/revoke"
        self.assertEqual(owner.post(revoke_url, {"version": 1}, "application/json").status_code, 200)
        self.assertEqual(owner.post(revoke_url, {"version": 2}, "application/json").status_code, 404)
        self.assertEqual(self.google_login(Client(), "sub-late", "late@example.com").status_code, 403)

    def test_last_owner_cannot_be_removed(self) -> None:
        create_tenant(name="Acme", kind=ProfileKind.COMPANY, owner_email="owner@example.com", actor="t")
        owner = self.signed_in("sub-owner", "owner@example.com")
        own_id = owner.get("/api/context").json()["acting"]["membership_id"]
        remove = f"/api/memberships/{own_id}/remove"
        self.assertEqual(owner.post(remove, {"version": 1}, "application/json").json()["error"], "last_owner")
        invited = owner.post("/api/invitations", {"email": "co@example.com", "role": "OWNER"}, "application/json")
        self.assertIn("expires_at", invited.json())
        co_owner = self.signed_in("sub-co", "co@example.com")
        co_id = co_owner.get("/api/context").json()["acting"]["membership_id"]
        self.assertEqual(
            owner.post(f"/api/memberships/{co_id}/remove", {"version": 1}, "application/json").status_code, 200
        )
        self.assertEqual(owner.post(remove, {"version": 1}, "application/json").status_code, 409)
        self.assertEqual(owner.get("/api/context").json()["acting"]["role"], Role.OWNER)

    def test_only_managers_invite_and_only_owners_invite_owners(self) -> None:
        create_tenant(name="Acme", kind=ProfileKind.COMPANY, owner_email="owner@example.com", actor="t")
        owner = self.signed_in("sub-owner", "owner@example.com")
        owner.post("/api/invitations", {"email": "client@example.com", "role": "CLIENT_REQUESTER"}, "application/json")
        owner.post("/api/invitations", {"email": "admin@example.com", "role": "ADMIN"}, "application/json")
        client_person = self.signed_in("sub-client", "client@example.com")
        admin = self.signed_in("sub-admin", "admin@example.com")
        body = {"email": "x@example.com", "role": "MEMBER"}
        self.assertEqual(client_person.post("/api/invitations", body, "application/json").status_code, 403)
        self.assertEqual(admin.post("/api/invitations", {**body, "role": "OWNER"}, "application/json").status_code, 400)
        self.assertEqual(admin.post("/api/invitations", body, "application/json").status_code, 201)
        self.assertEqual(admin.post("/api/invitations", {**body, "email": "bad"}, "application/json").status_code, 400)


class InvitationRevocationTests(IdentityTestCase):
    """E-073: revoking an invitation ends the person's open sessions and takes effect on the next request."""

    def setUp(self) -> None:
        super().setUp()
        self.tenant, _, self.owner_invitation = create_tenant(
            name="Acme", kind=ProfileKind.COMPANY, owner_email="owner@example.com", actor="service:tests"
        )
        self.owner = self.signed_in("sub-owner", "owner@example.com")

    def revoke(self, manager: Client, url: str, version: int) -> tuple[int, dict[str, Any]]:
        response = manager.post(url, {"version": version}, "application/json")
        return response.status_code, response.json()

    def membership_id(self, client: Client) -> str:
        """The client's membership in `self.tenant`."""
        found = client.get("/api/profiles").json()["profiles"]
        return next(str(p["membership_id"]) for p in found if p["tenant_id"] == str(self.tenant.tenant_id))

    def assert_last_revocation(self, url: str, role: str, membership_id: str | None = None) -> None:
        """The newest audit row describes revoking `url`, removing `membership_id` if given and nothing otherwise."""
        event = self.tenant_events(self.tenant.tenant_id)[-1]
        removed = {} if membership_id is None else {"membership_id": membership_id}
        self.assertEqual(
            (event["action"], event["result"], event["actor"], event["detail"]),
            (
                "membership.changed",
                "success",
                f"user:{self.person('sub-owner').pk}",
                {
                    "change": "invitation_revoked",
                    "invitation_id": url.split("/")[3],
                    "role": role,
                    "membership_removed": membership_id is not None,
                    "logins_invalidated": membership_id is not None,
                    **removed,
                },
            ),
        )

    def test_accepted_invitation_of_a_person_in_two_tenants(self) -> None:
        other, _, _ = create_tenant(
            name="Other", kind=ProfileKind.COMPANY, owner_email="member@example.com", actor="service:tests"
        )
        url = self.invite(self.owner, "member@example.com", "MEMBER")
        devices = [self.signed_in("sub-member", "member@example.com") for _ in range(2)]
        self.assertEqual(len(devices[0].get("/api/profiles").json()["profiles"]), 2)
        membership_id = self.membership_id(devices[0])

        # Acceptance made it version 2: a stale version changes nothing.
        self.assertEqual(self.revoke(self.owner, url, 1), (409, {"error": "version_conflict"}))
        self.assertEqual(devices[0].get("/api/me").status_code, 200)

        self.assertEqual(self.revoke(self.owner, url, 2), (200, {"revoked": True}))
        for device in devices:
            self.assertEqual(device.get("/api/me").status_code, 401)
        self.assertEqual(self.owner.get("/api/me").status_code, 200)  # nobody else is signed out
        self.assert_last_revocation(url, "MEMBER", membership_id)
        self.assertEqual(self.revoke(self.owner, url, 3), (404, {"error": "not_found"}))

        # Only the revoked tenant is lost: the person can sign in again to the other one.
        again = self.signed_in("sub-member", "member@example.com")
        self.assertEqual(
            [p["tenant_id"] for p in again.get("/api/profiles").json()["profiles"]], [str(other.tenant_id)]
        )

    def test_owner_invitations_are_protected(self) -> None:
        self.invite(self.owner, "admin@example.com", "ADMIN")
        admin = self.signed_in("sub-admin", "admin@example.com")
        own_url = f"/api/invitations/{self.owner_invitation.id}/revoke"
        self.assertEqual(self.revoke(admin, own_url, 2), (403, {"error": "forbidden"}))
        self.assertEqual(self.revoke(self.owner, own_url, 2), (409, {"error": "last_owner"}))
        self.assertEqual(self.owner.get("/api/context").json()["acting"]["role"], Role.OWNER)

        co_url = self.invite(self.owner, "co@example.com", "OWNER")
        self.assertEqual(self.revoke(admin, co_url, 1), (403, {"error": "forbidden"}))  # pending is protected too
        co_owner = self.signed_in("sub-co", "co@example.com")
        self.assertEqual(self.revoke(admin, co_url, 2), (403, {"error": "forbidden"}))
        self.assertEqual(co_owner.get("/api/me").status_code, 200)
        self.assertEqual(self.revoke(self.owner, co_url, 2), (200, {"revoked": True}))
        self.assertEqual(co_owner.get("/api/me").status_code, 401)
        self.assertEqual(self.revoke(self.owner, own_url, 2), (409, {"error": "last_owner"}))

    def test_pending_invitation_blocks_sign_in(self) -> None:
        first, second = (self.invite(self.owner, "late@example.com", "MEMBER") for _ in range(2))
        pointers = InvitedEmail.objects.filter(email="late@example.com")
        self.assertEqual(self.revoke(self.owner, first, 1), (200, {"revoked": True}))
        self.assertTrue(pointers.exists())  # the second invitation is still pending
        self.assertEqual(self.revoke(self.owner, second, 1), (200, {"revoked": True}))
        self.assertFalse(pointers.exists())
        self.assert_last_revocation(second, "MEMBER")
        self.assertEqual(self.google_login(Client(), "sub-late", "late@example.com").status_code, 403)

    def test_old_invitation_does_not_touch_a_newer_membership(self) -> None:
        old_url = self.invite(self.owner, "member@example.com", "MEMBER")
        old_id = self.membership_id(self.signed_in("sub-member", "member@example.com"))
        self.assertEqual(self.revoke(self.owner, f"/api/memberships/{old_id}/remove", 1), (200, {"removed": True}))
        self.invite(self.owner, "member@example.com", "ADMIN")
        member = self.signed_in("sub-member", "member@example.com")

        self.assertEqual(self.revoke(self.owner, old_url, 2), (200, {"revoked": True}))
        self.assert_last_revocation(old_url, "MEMBER")
        self.assertEqual(member.get("/api/context").json()["acting"]["role"], Role.ADMIN)  # still in, still signed in

    def test_duplicate_invitation_grants_nothing_to_revoke(self) -> None:
        url = self.invite(self.owner, "member@example.com", "MEMBER")
        member = self.signed_in("sub-member", "member@example.com")
        membership_id = self.membership_id(member)
        duplicate = self.invite(self.owner, "member@example.com", "ADMIN")
        self.signed_in("sub-member", "member@example.com")  # accepts the duplicate
        details = [event["detail"] for event in self.tenant_events(self.tenant.tenant_id)]
        self.assertIn(
            {
                "change": "already_member",
                "invitation_id": duplicate.split("/")[3],
                "membership_id": membership_id,
                "role": "MEMBER",
            },
            details,
        )

        self.assertEqual(self.revoke(self.owner, duplicate, 2), (200, {"revoked": True}))
        self.assert_last_revocation(duplicate, "ADMIN")
        self.assertEqual(member.get("/api/context").json()["acting"]["role"], Role.MEMBER)
        self.assertEqual(self.revoke(self.owner, url, 2), (200, {"revoked": True}))  # the one that granted it
        self.assertEqual(member.get("/api/me").status_code, 401)

    def test_session_unknown_to_allauth_is_invalidated(self) -> None:
        create_tenant(name="Other", kind=ProfileKind.COMPANY, owner_email="member@example.com", actor="service:tests")
        url = self.invite(self.owner, "member@example.com", "MEMBER")
        member = self.signed_in("sub-member", "member@example.com")
        UserSession.objects.filter(user=self.person("sub-member")).delete()
        stored = Session.objects.filter(session_key=member.session.session_key)

        self.assertEqual(self.revoke(self.owner, url, 2), (200, {"revoked": True}))
        self.assertTrue(stored.exists())  # nothing pointed at it, so only the epoch can end it
        self.assertEqual(len(memberships_of(self.person("sub-member"))), 1)  # the other tenant does not keep it alive
        self.assertEqual(member.get("/api/me").status_code, 401)
        self.assertFalse(stored.exists())

    def test_operator_invitations_belong_to_the_platform(self) -> None:
        def invite_operator(email: str, role: str) -> str:
            tenant_id = self.tenant.tenant_id
            with tenant_context(tenant_id):
                profile_id = self.owner_invitation.profile_id
                invitation = create_invitation(tenant_id, profile_id, email, role, grants_operator=True)
            return f"/api/invitations/{invitation.id}/revoke"

        forbidden = (403, {"error": "forbidden"})
        url = invite_operator("operator@example.com", Role.ADMIN)
        self.assertEqual(self.revoke(self.owner, url, 1), forbidden)  # pending: the tenant's owner is no operator
        operator = self.signed_in("sub-operator", "operator@example.com")
        for manager in (self.owner, operator):  # accepted: nobody, through a tenant endpoint
            self.assertEqual(self.revoke(manager, url, 2), forbidden)
        self.assertTrue(operator.get("/api/me").json()["is_operator"])
        pending = invite_operator("second@example.com", Role.MEMBER)
        self.assertEqual(self.revoke(operator, pending, 1), (200, {"revoked": True}))

    def test_ending_ones_own_access_answers_cleanly(self) -> None:
        url = self.invite(self.owner, "co@example.com", "OWNER")
        co_owner = self.signed_in("sub-co", "co@example.com")
        self.assertEqual(self.revoke(co_owner, url, 2), (200, {"revoked": True}))
        self.assertEqual(co_owner.get("/api/me").status_code, 401)

        self.invite(self.owner, "co@example.com", "OWNER")
        co_owner = self.signed_in("sub-co", "co@example.com")
        remove = f"/api/memberships/{self.membership_id(co_owner)}/remove"
        self.assertEqual(self.revoke(co_owner, remove, 1), (200, {"removed": True}))
        self.assertEqual(co_owner.get("/api/me").status_code, 401)
        self.assertEqual(self.owner.get("/api/me").status_code, 200)

    def test_switch_clears_modified_and_logout_rolls_back_on_flush_error(self) -> None:
        create_tenant(name="One", kind=ProfileKind.COMPANY, owner_email="me@example.com", actor="service:tests")
        create_tenant(name="Two", kind=ProfileKind.INDIVIDUAL, owner_email="me@example.com", actor="service:tests")
        client = self.signed_in("sub-me", "me@example.com")
        mine = client.get("/api/profiles").json()["profiles"]
        first_id, second_id = mine[0]["membership_id"], mine[1]["membership_id"]

        # Reproducing delayed response completion: switch_profile saves inside the tx and clears `modified`
        # so SessionMiddleware does not write stale state over a newer switch during response processing.
        from django.contrib.sessions.backends.db import SessionStore

        orig_save = SessionStore.save
        saves = 0

        def counting_save(sess: SessionStore, *args: Any, **kwargs: Any) -> Any:
            nonlocal saves
            saves += 1
            return orig_save(sess, *args, **kwargs)

        with patch.object(SessionStore, "save", counting_save):
            res = client.post("/api/context/switch", {"membership_id": second_id}, "application/json")
            self.assertEqual(res.status_code, 200)
            self.assertEqual(saves, 1)
        self.assertEqual(client.get("/api/context").json()["acting"]["membership_id"], second_id)
        self.assertNotEqual(first_id, second_id)

        # Logout wraps audit + session flush in one transaction: a flush failure leaves no auth.logout row.
        before = len(self.platform_events())
        with (
            patch.object(SessionStore, "flush", side_effect=RuntimeError("session store down")),
            self.assertRaises(RuntimeError),
        ):
            client.post("/accounts/logout/")
        self.assertEqual(len(self.platform_events()), before)
        self.assertEqual(client.get("/api/me").status_code, 200)

    def test_stale_person_acceptance_preserves_operator_and_tenants(self) -> None:
        t1, _, _ = create_tenant(
            name="OpCo",
            kind=ProfileKind.COMPANY,
            owner_email="both@example.com",
            actor="service:tests",
            grants_operator=True,
        )
        t2, _, _ = create_tenant(
            name="ClientCo", kind=ProfileKind.COMPANY, owner_email="both@example.com", actor="service:tests"
        )
        person = Person(email="both@example.com")
        person.set_unusable_password()
        person.save()
        stale_copy = Person.objects.get(pk=person.pk)
        # First acceptance in t1 grants is_operator + appends t1; simulate stale_copy accepting t2.
        with tenant_context(t1.tenant_id):
            inv1 = Invitation.objects.get(email="both@example.com")
            inv1.save()
        self.assertEqual(accept_invitations(person, "both@example.com"), 2)
        # Now invite to a third tenant and accept through stale_copy (is_operator=False, tenant_ids=[]).
        t3, _, _ = create_tenant(
            name="ThirdCo", kind=ProfileKind.COMPANY, owner_email="both@example.com", actor="service:tests"
        )
        self.assertEqual(accept_invitations(stale_copy, "both@example.com"), 1)
        reloaded = Person.objects.get(pk=person.pk)
        self.assertTrue(reloaded.is_operator)
        self.assertEqual(set(reloaded.tenant_ids), {t1.tenant_id, t2.tenant_id, t3.tenant_id})

    def test_invitation_of_another_tenant_or_profile_is_not_found(self) -> None:
        create_tenant(name="Other", kind=ProfileKind.COMPANY, owner_email="other@example.com", actor="service:tests")
        other = self.signed_in("sub-other", "other@example.com")
        url = self.invite(self.owner, "member@example.com", "MEMBER")
        self.assertEqual(self.revoke(other, url, 1), (404, {"error": "not_found"}))

        tenant_id = self.tenant.tenant_id
        with tenant_context(tenant_id):
            second = Profile.objects.create(tenant=self.tenant, kind=ProfileKind.COMPANY, name="Second")
            invitation = create_invitation(tenant_id, second.id, "second@example.com", Role.MEMBER)
        url = f"/api/invitations/{invitation.id}/revoke"
        self.assertEqual(self.revoke(self.owner, url, 1), (404, {"error": "not_found"}))
        with tenant_context(tenant_id):
            self.assertFalse(Invitation.objects.exclude(revoked_at=None).exists())

    def test_manager_is_checked_again_under_the_lock(self) -> None:
        """The middleware read the membership just before another request demoted or removed it."""
        self.invite(self.owner, "admin@example.com", "ADMIN")
        admin = self.signed_in("sub-admin", "admin@example.com")
        url = self.invite(self.owner, "late@example.com", "MEMBER")
        (stale,) = memberships_of(self.person("sub-admin"))
        (stale_owner,) = memberships_of(self.person("sub-owner"))
        tenant_id = self.tenant.tenant_id
        requests: tuple[tuple[str, dict[str, Any]], ...] = (
            ("/api/invitations", {"email": "new@example.com", "role": "MEMBER"}),
            (url, {"version": 1}),
            (f"/api/memberships/{stale.pk}/remove", {"version": 1}),
        )
        for change in ("demoted", "removed"):
            with tenant_context(tenant_id):
                row = Membership.objects.filter(pk=stale.pk)
                if change == "demoted":
                    row.update(role=Role.MEMBER)
                else:
                    row.delete()
            with patch("presence_core.identity.middleware.memberships_of", return_value=[stale]):
                for target, body in requests:
                    with self.subTest(change=change, target=target):
                        self.assertEqual(admin.post(target, body, "application/json").status_code, 403)

        with tenant_context(tenant_id):
            Membership.objects.filter(pk=stale_owner.pk).update(role=Role.ADMIN)
        with patch("presence_core.identity.middleware.memberships_of", return_value=[stale_owner]):
            body = {"email": "new@example.com", "role": "OWNER"}
            response = self.owner.post("/api/invitations", body, "application/json")
        self.assertEqual((response.status_code, response.json()), (400, {"error": "invalid_role"}))
        with tenant_context(tenant_id):
            self.assertFalse(Invitation.objects.filter(email="new@example.com").exists())
            self.assertFalse(Invitation.objects.exclude(revoked_at=None).exists())


class OperatorTests(IdentityTestCase):
    def test_operator_creates_tenants_without_authority_inside_them(self) -> None:
        call_command(
            "bootstrap_operator", email="operator@example.com", tenant_name="Operator", stdout=open("/dev/null", "w")
        )
        operator = self.signed_in("sub-operator", "operator@example.com")
        self.assertTrue(operator.get("/api/me").json()["is_operator"])

        created = operator.post(
            "/api/tenants",
            {"name": "Client Co", "kind": "COMPANY", "owner_email": "c@example.com"},
            "application/json",
        )
        self.assertEqual(created.status_code, 201)
        (event,) = self.tenant_events(UUID(created.json()["tenant_id"]))
        self.assertEqual(
            (event["action"], event["result"], event["actor"], event["profile_id"]),
            ("tenant.created", "success", f"user:{self.person('sub-operator').pk}", created.json()["profile_id"]),
        )
        # No implicit authority: the operator is not a member of the tenant they created.
        self.assertEqual([p["tenant_name"] for p in operator.get("/api/profiles").json()["profiles"]], ["Operator"])

        # Without any membership the operator stays signed in but has no acting tenant and cannot write.
        person = self.person("sub-operator")
        membership = memberships_of(person)[0]
        with tenant_context(membership.tenant_id):
            Membership.objects.filter(pk=membership.pk).delete()
        self.assertIsNone(operator.get("/api/context").json()["acting"])
        self.assertEqual(
            operator.post(
                "/api/invitations", {"email": "x@example.com", "role": "MEMBER"}, "application/json"
            ).status_code,
            403,
        )
        with self.assertRaises(DatabaseError):  # nor through the runtime role without a tenant context
            Invitation.objects.create(
                tenant_id=membership.tenant_id, profile_id=membership.profile_id, email="x@x.io", role="MEMBER"
            )

    def test_only_the_operator_creates_tenants(self) -> None:
        create_tenant(name="Acme", kind=ProfileKind.COMPANY, owner_email="owner@example.com", actor="t")
        owner = self.signed_in("sub-owner", "owner@example.com")
        body = {"name": "Mine", "kind": "COMPANY", "owner_email": "owner@example.com"}
        self.assertEqual(owner.post("/api/tenants", body, "application/json").status_code, 403)
        self.assertEqual(Client().post("/api/tenants", body, "application/json").status_code, 401)


@tag("integration")
class IdentityIsolationTests(TenantIsolationTestCase):
    tenant_tables = IDENTITY_TABLES

    def setUp(self) -> None:
        self.people = {}
        self.profiles = {}
        for tenant in (TENANT_A, TENANT_B):
            self.seed(tenant, Tenant, name=str(tenant), state=TenantState.ACTIVE)
            self.profiles[tenant] = self.seed(tenant, Profile, kind=ProfileKind.COMPANY, name="p")
            person = Person(email=f"{tenant}@example.com")
            person.set_unusable_password()
            person.save(using="migrator")
            self.people[tenant] = person

    def test_new_tables_are_protected(self) -> None:
        self.assertEqual(unprotected_tenant_tables(), [])

    def test_tenant_isolated(self) -> None:
        Tenant.objects.using("migrator").all()  # rows seeded in setUp; isolation of the tenant row itself:
        with tenant_context(TENANT_A):
            self.assertEqual(list(Tenant.objects.values_list("pk", flat=True)), [TENANT_A])
            self.assertEqual(Tenant.objects.filter(pk=TENANT_B).update(name="x"), 0)
        with self.assertRaises(DatabaseError), tenant_context(TENANT_A):
            Tenant.objects.create(tenant_id=uuid4(), name="sneaky")
        self.assertEqual(Tenant.objects.count(), 0)

    def test_profile_isolated(self) -> None:
        with connections["migrator"].cursor() as cursor:  # drop setUp's profiles: the helper expects one row per tenant
            cursor.execute("TRUNCATE presence_identity_profile CASCADE")
        self.assert_crud_isolated(Profile, lambda t: {"kind": ProfileKind.COMPANY, "name": "q"})

    def test_membership_isolated(self) -> None:
        self.assert_crud_isolated(
            Membership,
            lambda t: {"person": self.people[t], "profile": self.profiles[t], "role": Role.MEMBER},
        )

    def test_invitation_isolated(self) -> None:
        self.assert_crud_isolated(
            Invitation, lambda t: {"profile": self.profiles[t], "email": f"{uuid4()}@example.com", "role": Role.MEMBER}
        )

    def test_profile_of_another_tenant_cannot_be_referenced(self) -> None:
        for model, extra in ((Membership, {"person": self.people[TENANT_A]}), (Invitation, {"email": "a@example.com"})):
            with self.subTest(model.__name__), self.assertRaises(IntegrityError), tenant_context(TENANT_A):
                model.objects.create(tenant_id=TENANT_A, profile=self.profiles[TENANT_B], role=Role.MEMBER, **extra)

    def test_granted_membership_of_another_tenant_cannot_be_referenced(self) -> None:
        membership_a = self.seed(
            TENANT_A, Membership, person=self.people[TENANT_A], profile=self.profiles[TENANT_A], role=Role.MEMBER
        )
        membership_b = self.seed(
            TENANT_B, Membership, person=self.people[TENANT_B], profile=self.profiles[TENANT_B], role=Role.MEMBER
        )
        with self.subTest("cross_tenant_insert"), self.assertRaises(IntegrityError), tenant_context(TENANT_A):
            Invitation.objects.create(
                tenant_id=TENANT_A,
                profile=self.profiles[TENANT_A],
                email="a@example.com",
                role=Role.MEMBER,
                granted_membership=membership_b,
            )
        with tenant_context(TENANT_A):
            inv = Invitation.objects.create(
                tenant_id=TENANT_A,
                profile=self.profiles[TENANT_A],
                email="ok@example.com",
                role=Role.MEMBER,
                granted_membership=membership_a,
            )
        with self.subTest("cross_tenant_update"), self.assertRaises(IntegrityError), tenant_context(TENANT_A):
            Invitation.objects.filter(pk=inv.pk).update(granted_membership=membership_b)
        # Deleting the same-tenant membership clears only granted_membership_id, preserving tenant_id.
        with tenant_context(TENANT_A):
            Membership.objects.filter(pk=membership_a.pk).delete()
            inv.refresh_from_db()
            self.assertIsNone(inv.granted_membership_id)
            self.assertEqual(inv.tenant_id, TENANT_A)

    def test_pointers_lead_only_to_rows_rls_allows(self) -> None:
        """Person.tenant_ids and InvitedEmail are hints: every row they point at is re-read under that tenant."""
        me, other = self.people[TENANT_A], self.people[TENANT_B]
        mine = self.seed(TENANT_A, Membership, person=me, profile=self.profiles[TENANT_A], role="OWNER")
        self.seed(TENANT_B, Membership, person=other, profile=self.profiles[TENANT_B], role="OWNER")
        # A pointer to a tenant where the person has no membership (stale, or forged) finds nothing there.
        me.tenant_ids = [TENANT_A, TENANT_B]
        self.assertEqual([m.pk for m in memberships_of(me)], [mine.pk])

        self.seed(TENANT_B, Invitation, profile=self.profiles[TENANT_B], email="me@example.com", role="MEMBER")
        InvitedEmail.objects.create(email="me@example.com", tenant_ref=TENANT_A)  # stale: nothing pending in A
        InvitedEmail.objects.create(email="me@example.com", tenant_ref=TENANT_B)
        self.assertTrue(has_pending_invitation("me@example.com"))
        self.assertFalse(has_pending_invitation("you@example.com"))
        self.assertEqual(accept_invitations(other, "me@example.com"), 1)
        self.assertFalse(InvitedEmail.objects.exists())  # used and stale pointers are removed
        self.assertEqual(accept_invitations(other, "me@example.com"), 0)  # an invitation is used once
        other.refresh_from_db()
        self.assertEqual(other.tenant_ids, [TENANT_B])


@tag("integration")
class IdentityMigrationTests(SimpleTestCase):
    databases = {"default", "migrator"}

    def test_identity_migrations_reverse_and_reapply(self) -> None:
        call_command("migrate", "presence_identity", "0003", database="migrator", verbosity=0)
        with connections["migrator"].cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM information_schema.columns WHERE table_schema = 'public' "
                "AND column_name IN ('session_epoch', 'granted_membership_id')"
            )
            self.assertEqual(cursor.fetchone()[0], 0)
        call_command("migrate", "presence_identity", "zero", database="migrator", verbosity=0)
        with connections["migrator"].cursor() as cursor:
            cursor.execute("SELECT to_regclass('presence_identity_membership')")
            self.assertIsNone(cursor.fetchone()[0])
        call_command("migrate", database="migrator", verbosity=0)
        self.assertEqual(unprotected_tenant_tables("migrator"), [])
