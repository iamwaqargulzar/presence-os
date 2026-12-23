"""Registry read and write paths (R0-007). Read interface for R0-011 and R1-012: `load_registry()`.

The runtime role can only read these tables. Writes run only inside `manage.py migrate` (the owner role, R0-003):
`sync_registry` re-applies `registry_seed.json` after every migrate, so a registry change is a data-file edit
followed by `make migrate`, with no code change.
"""

import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from django.apps import apps as global_apps
from django.apps.registry import Apps
from django.db import DEFAULT_DB_ALIAS, connections, transaction
from django.utils import timezone

from presence_core.ai.gateway import Registry, RunContext, Status, check_transition
from presence_core.audit import AuditEvent, append_audit

if TYPE_CHECKING:
    from presence_core.ai.models import ExecutionProfile

logger = logging.getLogger("presence.ai")
SEED_FILE = Path(__file__).with_name("registry_seed.json")
APPLIED_BY = "service:migrate"
NEW_PROFILE_STATUSES = {Status.DISCOVERED, Status.CANDIDATE}
IMMUTABLE_FIELDS = {
    "models": frozenset({"provider", "provider_model_id", "version", "locality"}),
    "harnesses": frozenset({"version"}),
    "profiles": frozenset({"model_id", "harness_id", "credential_class", "reasoning", "context_strategy", "adapter"}),
}
STATUS_TARGETS = {
    "profiles": ("ai.profile_status", "execution_profile"),
    "harnesses": ("ai.harness_status", "harness"),
    "controllers": ("ai.controller_status", "controller"),
}
# Section in the data file -> (model name, primary-key field). Order matters: references come first.
SECTIONS = (
    ("models", "AiModel", "id"),
    ("harnesses", "Harness", "id"),
    ("controllers", "DevelopmentController", "id"),
    ("profiles", "ExecutionProfile", "id"),
    ("routes", "TaskClassRoute", "task_class"),
)


def load_registry(using: str = DEFAULT_DB_ALIAS) -> Registry:
    from presence_core.ai.models import ExecutionProfile, TaskClassRoute

    profiles = ExecutionProfile.objects.using(using).select_related("model", "harness")
    return Registry(
        profiles={p.id: p for p in profiles},
        routes={r.task_class: list(r.profiles) for r in TaskClassRoute.objects.using(using)},
        approval_recorded=approval_recorded,
    )


def approval_recorded(ctx: RunContext, profile_id: str) -> bool:
    """A gateway approval must match the task and profile and must not belong to a devctl run."""
    from presence_core.ai.models import RunApproval

    if ctx.approval_id is None or ctx.task_id is None:
        return False
    return RunApproval.objects.filter(
        id=ctx.approval_id,
        task_id=ctx.task_id,
        execution_profile_id=profile_id,
        run_id__isnull=True,
        expires_at__gt=timezone.now(),
    ).exists()


def profile_contract(profile: ExecutionProfile) -> dict[str, Any]:
    """The profile in the contracts/schemas/execution-profile.schema.json shape (empty strings become null)."""
    model, harness = profile.model, profile.harness
    return {
        "id": profile.id,
        "model": {"provider": model.provider, "id": model.provider_model_id, "version": model.version or None},
        "harness": {"id": harness.id, "version": harness.version},
        "reasoning": profile.reasoning,
        "context_strategy": profile.context_strategy,
        "cache_strategy": profile.cache_strategy or None,
        "qualified_roles": profile.qualified_roles,
        "status": profile.status,
        "benchmark_summary": profile.benchmark_summary,
        "credential_class": profile.credential_class,
        "credential_ref": profile.credential_ref or None,
        "adapter": profile.adapter or None,
        "revision": profile.revision,
    }


def read_seed() -> dict[str, list[dict[str, Any]]]:
    data: dict[str, list[dict[str, Any]]] = json.loads(SEED_FILE.read_text())
    return data


def apply_registry_data(data: dict[str, Any], using: str, apps: Apps = global_apps) -> list[str]:
    """Insert or update registry entries as the owner role; a changed entry gets revision + 1.

    Rejects: a `revision` key; routes to unknown profiles; a new profile that is not DISCOVERED or CANDIDATE; an
    invalid status transition; changes to immutable fields under an existing ID.
    Audits every status change and field diff. Returns the changed keys ("section:key").
    """
    diffs: dict[str, list[dict[str, Any]]] = {}
    with transaction.atomic(using=using):
        Profile = apps.get_model("presence_core", "ExecutionProfile")
        profile_ids = {p["id"] for p in data.get("profiles", [])}
        profile_ids |= set(Profile.objects.using(using).values_list("id", flat=True))
        for route in data.get("routes", []):
            if unknown := set(route["profiles"]) - profile_ids:
                raise ValueError(f"route {route['task_class']} names unknown profiles {sorted(unknown)}")
        for section, model_name, key in SECTIONS:
            Model = apps.get_model("presence_core", model_name)
            for entry in data.get(section, []):
                if "revision" in entry:
                    raise ValueError(f"{section}:{entry[key]} sets revision; revisions are assigned on apply")
                fields = {k: v for k, v in entry.items() if k != key}
                name = f"{section}:{entry[key]}"
                obj = Model.objects.using(using).select_for_update().filter(**{key: entry[key]}).first()
                if obj is None:
                    if section == "profiles" and entry.get("status") not in NEW_PROFILE_STATUSES:
                        raise ValueError(f"new profile {entry[key]} must start as DISCOVERED or CANDIDATE")
                    Model.objects.using(using).create(**entry)
                    diff = {f: (None, v) for f, v in fields.items()}
                else:
                    diff = {f: (getattr(obj, f), v) for f, v in fields.items() if getattr(obj, f) != v}
                    if not diff:
                        continue
                    immutable = diff.keys() & IMMUTABLE_FIELDS.get(section, frozenset())
                    if section == "harnesses" and "version" in immutable and obj.version in ("", "unpinned"):
                        version = fields["version"]
                        if isinstance(version, str) and version.strip() not in ("", "unpinned"):
                            immutable.remove("version")
                    if immutable & {"model_id", "harness_id"}:
                        raise ValueError(f"profile {entry[key]} changes model or harness; create a new profile ID")
                    if immutable:
                        raise ValueError(f"{name} changes immutable fields {sorted(immutable)}")
                    if section in STATUS_TARGETS and "status" in diff:
                        check_transition(obj.status, fields["status"])
                        _audit_status(section, entry[key], obj.status, fields["status"], obj.revision + 1, using)
                    for f in diff:
                        setattr(obj, f, fields[f])
                    obj.revision += 1
                    obj.save(using=using)
                # Field names such as credential_ref would trigger redaction as keys.
                diffs[name] = [{"field": f, "old": old, "new": new} for f, (old, new) in diff.items()]
        changed = list(diffs)
        if changed:
            append_audit(
                AuditEvent(
                    action="ai.registry_apply",
                    result="success",
                    actor=APPLIED_BY,
                    detail={"changed": changed, "diffs": diffs},
                ),
                using=using,
            )
    return changed


def _audit_status(section: str, entry_id: str, previous: str, status: str, revision: int, using: str) -> None:
    action, target = STATUS_TARGETS[section]
    append_audit(
        AuditEvent(
            action=action,
            result="success",
            actor=APPLIED_BY,
            target=f"{target}:{entry_id}",
            execution_profile_id=entry_id if section == "profiles" else None,
            detail={"from": previous, "to": status, "revision": revision},
        ),
        using=using,
    )


def sync_registry(using: str = DEFAULT_DB_ALIAS, apps: Apps = global_apps, **kwargs: Any) -> None:
    """post_migrate receiver: apply the seed file. Skips a database migrated back below the registry tables."""
    if "presence_core_taskclassroute" in connections[using].introspection.table_names():
        data = read_seed()
        apply_registry_data(data, using, apps)
        for name in unlisted_entries(data, using, apps):
            logger.warning("registry_entry_not_in_seed", extra={"fields": {"entry": name}})


def unlisted_entries(data: dict[str, Any], using: str, apps: Apps = global_apps) -> list[str]:
    """Database entries the seed no longer lists. Retire them (status RETIRED) instead of deleting them."""
    missing = []
    for section, model_name, key in SECTIONS:
        listed = {e[key] for e in data.get(section, [])}
        stored = apps.get_model("presence_core", model_name).objects.using(using).values_list(key, flat=True)
        missing += [f"{section}:{k}" for k in stored if k not in listed]
    return missing
