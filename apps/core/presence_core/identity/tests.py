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
from django.contrib.auth import authenticate
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import DatabaseError, IntegrityError, connections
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
from presence_core.identity.signals import ACTING_SESSION_KEY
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

    def resolve(self, memberships: list[Membership], chosen: str | None, operator: bool = False) -> Any:
        request = RequestFactory().get("/")
        request.user = Person(id=uuid4(), is_operator=operator)
        request.session = {ACTING_SESSION_KEY: chosen} if chosen else {}  # type: ignore[assignment]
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

    def audit_actions(self, logs: Any) -> list[str]:
        return [record.fields["audit"]["action"] for record in logs.records]

    def person(self, sub: str) -> Person:
        person: Person = SocialAccount.objects.get(uid=sub).user
        return person


class GoogleSignInTests(IdentityTestCase):
    def test_invited_sign_in_joins_the_profile(self) -> None:
        tenant, profile, _ = create_tenant(
            name="Acme", kind=ProfileKind.COMPANY, owner_email="Owner@Example.com", actor="t"
        )
        with self.assertLogs("presence.audit") as logs:
            client = self.signed_in("sub-owner", "owner@example.com")
        self.assertEqual(self.audit_actions(logs), ["membership.changed", "auth.login"])
        context = client.get("/api/context").json()["acting"]
        self.assertEqual((context["tenant_id"], context["profile_id"]), (str(tenant.tenant_id), str(profile.id)))
        self.assertEqual(context["role"], Role.OWNER)
        person = self.person("sub-owner")
        self.assertEqual(
            (person.email, person.is_operator, person.has_usable_password()), ("owner@example.com", False, False)
        )
        with self.assertLogs("presence.audit") as logs:
            client.post("/accounts/logout/")
        self.assertEqual(self.audit_actions(logs), ["auth.logout"])
        self.assertEqual(client.get("/api/me").status_code, 401)

    def assert_denied_leaves_nothing(self, response: Any, logs: Any) -> None:
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.audit_actions(logs), ["auth.login_failed"])
        self.assertEqual(Person.objects.count(), 0)
        self.assertEqual(SocialAccount.objects.count(), 0)
        self.assertEqual(Session.objects.count(), 0)
        with connections["migrator"].cursor() as cursor:
            cursor.execute("SELECT count(*) FROM account_emailaddress")
            self.assertEqual(cursor.fetchone()[0], 0)

    def test_uninvited_account_creates_nothing(self) -> None:
        create_tenant(name="Acme", kind=ProfileKind.COMPANY, owner_email="owner@example.com", actor="t")
        with self.assertLogs("presence.audit") as logs:
            response = self.google_login(Client(), "sub-stranger", "stranger@example.com")
        self.assert_denied_leaves_nothing(response, logs)

    def test_unverified_email_is_not_an_invitation_match(self) -> None:
        create_tenant(name="Acme", kind=ProfileKind.COMPANY, owner_email="owner@example.com", actor="t")
        with self.assertLogs("presence.audit") as logs:
            response = self.google_login(Client(), "sub-x", "owner@example.com", verified=False)
        self.assert_denied_leaves_nothing(response, logs)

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
        with self.assertLogs("presence.audit") as logs:
            response = client.get("/accounts/google/login/callback/", {"code": "c", "state": "forged"})
        self.assertNotEqual(response.status_code, 302)
        self.assertEqual(self.audit_actions(logs), ["auth.login_failed"])
        self.assertEqual(Person.objects.count(), 0)

    def test_connect_cannot_link_a_second_google_account(self) -> None:
        create_tenant(name="Acme", kind=ProfileKind.COMPANY, owner_email="owner@example.com", actor="t")
        create_tenant(name="Other", kind=ProfileKind.COMPANY, owner_email="second@example.com", actor="t")
        client = self.signed_in("sub-owner", "owner@example.com")
        with self.assertLogs("presence.audit") as logs:
            response = self.google_login(client, "sub-second", "second@example.com", process="connect")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.audit_actions(logs), ["auth.login_failed"])
        self.assertEqual(logs.records[0].fields["audit"]["detail"], {"reason": "connect_disabled"})  # type: ignore[attr-defined]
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
        with self.assertLogs("presence.audit") as logs:
            response = self.google_login(Client(), "sub-owner", "owner@example.com")
        self.assert_denied_leaves_nothing(response, logs)
        self.assertFalse(InvitedEmail.objects.exists())  # the expired pointer is gone

    def test_invitation_revoked_during_sign_in_leaves_nothing(self) -> None:
        # pre_social_login saw an invitation, but it is gone by save_user: the new person is rolled back.
        with (
            patch("presence_core.identity.adapter.has_pending_invitation", return_value=True),
            self.assertLogs("presence.audit") as logs,
        ):
            response = self.google_login(Client(), "sub-late", "late@example.com")
        self.assert_denied_leaves_nothing(response, logs)

    def test_provider_error_text_is_not_audited(self) -> None:
        request = RequestFactory().get("/accounts/google/login/callback/")
        adapter = InvitationOnlyAdapter()
        for error, logged in (("cancelled", "cancelled"), ("<script>secret text from provider", "other")):
            with self.subTest(error), self.assertLogs("presence.audit") as logs:
                adapter.on_authentication_error(request, None, error=error)
            self.assertEqual(logs.records[0].fields["audit"]["detail"], {"error": logged})  # type: ignore[attr-defined]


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
        with self.assertLogs("presence.audit") as logs:
            response = client.post(
                "/api/context/switch", {"membership_id": mine[1]["membership_id"]}, "application/json"
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.audit_actions(logs), ["auth.profile_switch"])
        self.assertEqual(logs.records[0].fields["audit"]["tenant_id"], UUID(mine[1]["tenant_id"]))  # type: ignore[attr-defined]
        self.assertEqual(client.get("/api/context").json()["acting"]["membership_id"], mine[1]["membership_id"])

        foreign = other.get("/api/profiles").json()["profiles"][0]["membership_id"]
        for target in (foreign, str(uuid4()), "not-a-uuid"):
            with self.subTest(target), self.assertLogs("presence.audit") as logs:
                response = client.post("/api/context/switch", {"membership_id": target}, "application/json")
                self.assertEqual(response.status_code, 403)
                self.assertEqual([r.fields["audit"]["result"] for r in logs.records], ["denied"])  # type: ignore[attr-defined]
        self.assertEqual(client.get("/api/context").json()["acting"]["membership_id"], mine[1]["membership_id"])


class MembershipChangeTests(IdentityTestCase):
    def test_removal_and_revocation_take_effect_on_next_request(self) -> None:
        create_tenant(name="Acme", kind=ProfileKind.COMPANY, owner_email="owner@example.com", actor="t")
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
        with self.assertLogs("presence.audit") as logs:
            self.assertEqual(owner.post(url, {"version": 1}, "application/json").status_code, 200)
        self.assertEqual(self.audit_actions(logs), ["membership.changed"])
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


class OperatorTests(IdentityTestCase):
    def test_operator_creates_tenants_without_authority_inside_them(self) -> None:
        call_command(
            "bootstrap_operator", email="operator@example.com", tenant_name="Operator", stdout=open("/dev/null", "w")
        )
        operator = self.signed_in("sub-operator", "operator@example.com")
        self.assertTrue(operator.get("/api/me").json()["is_operator"])

        with self.assertLogs("presence.audit") as logs:
            created = operator.post(
                "/api/tenants",
                {"name": "Client Co", "kind": "COMPANY", "owner_email": "c@example.com"},
                "application/json",
            )
        self.assertEqual(created.status_code, 201)
        self.assertEqual(self.audit_actions(logs), ["tenant.created"])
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
        call_command("migrate", "presence_identity", "zero", database="migrator", verbosity=0)
        with connections["migrator"].cursor() as cursor:
            cursor.execute("SELECT to_regclass('presence_identity_membership')")
            self.assertIsNone(cursor.fetchone()[0])
        call_command("migrate", database="migrator", verbosity=0)
        self.assertEqual(unprotected_tenant_tables("migrator"), [])
