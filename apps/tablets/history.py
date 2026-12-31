# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Department-admin installation history for one authorized tablet."""

from django.core.paginator import Page, Paginator
from django.db.models import BigIntegerField, Exists, F, OuterRef, Q, Subquery, TextField, Value
from django.db.models.fields.json import KT
from django.db.models.functions import Cast

from apps.audit.models import AuditEvent
from apps.tablets.models import AdoptionRequest, AppInstallation, InstallationVersionChange, Tablet

_INITIATED = "tablet.installation_replacement_initiated"
_ADOPTED = "tablet.adopted"
_REVOKED = "tablet.installation_revoked"
_TABLET_LABELS = {
    _INITIATED: "Re-provisioning initiated",
    "tablet.lost": "Tablet marked as lost",
    "tablet.recovered": "Tablet recovered",
    "tablet.retired": "Tablet retired",
}
_INSTALLATION_LABELS = {
    _ADOPTED: "FireDash adopted",
    "tablet.became_stale": "Installation became stale",
    "tablet.stale_auto_recovered": "Installation recovered",
    _REVOKED: "Installation revoked",
}


def _version(version: str, build: int | None) -> str:
    return version if build is None else f"{version} ({build})"


def _change_label(row) -> str:
    new = _version(row["new_version"], row["new_build"])
    if row["previous_version"] != row["new_version"]:
        label = "New app version detected"
    elif row["previous_build"] is None:
        return f"App build detected · {new}"
    else:
        label = "New app build detected"
    return f"{label} · {_version(row['previous_version'], row['previous_build'])} → {new}"


def _adoptions(tablet, ids, initiations):
    # Completion writes both timestamps together. Never infer a replacement
    # from chronological proximity or use the installation's mutable build.
    completed = AdoptionRequest.objects.filter(
        invitation__tablet=tablet,
        installation_uuid=OuterRef("installation_uuid"),
        completed_at=OuterRef("adopted_at"),
        app_version=OuterRef("adopted_app_version"),
    )
    replacements = completed.annotate(invitation_text=Cast("invitation_id", TextField())).filter(
        invitation_text__in=initiations.values(invitation=KT("metadata__adoption_invitation_id"))
    )
    rows = tablet.installations.filter(pk__in=ids).values(
        "id",
        "adopted_app_version",
        original_build=Subquery(completed.values("app_build")[:1]),
        replacement=Exists(replacements),
    )
    return {
        row["id"]: ("FireDash re-provisioned" if row["replacement"] else "FireDash adopted")
        + " · "
        + _version(row["adopted_app_version"], row["original_build"])
        for row in rows
    }


def _lifecycle_rows(events):
    return events.values(
        "id",
        "timestamp",
        "action",
        "target_uuid",
        previous_version=Value(None, output_field=TextField()),
        previous_build=Value(None, output_field=BigIntegerField()),
        new_version=Value(None, output_field=TextField()),
        new_build=Value(None, output_field=BigIntegerField()),
    )


def _events(tablet, audit, tablet_target):
    lifecycle = audit.filter(
        (tablet_target & Q(action__in=_TABLET_LABELS))
        | Q(
            action__in=_INSTALLATION_LABELS,
            target_type="app_installation",
            target_uuid__in=tablet.installations.values("pk"),
        )
    )
    # Loss and retirement revoke current installations without a separate
    # installation audit event. Prefer the direct audit record when present.
    direct = audit.filter(
        action=_REVOKED, target_type="app_installation", target_uuid=OuterRef("pk")
    )
    revocations = tablet.installations.filter(
        ~Exists(direct), status=AppInstallation.Status.REVOKED, revoked_at__isnull=False
    ).annotate(timestamp=F("revoked_at"), action=Value(_REVOKED), target_uuid=F("pk"))
    changes = (
        InstallationVersionChange.objects.filter(installation__tablet=tablet)
        .annotate(action=Value("change"))
        .values(
            "id",
            "detected_at",
            "action",
            "installation_id",
            "previous_version",
            "previous_build",
            "new_version",
            "new_build",
        )
    )
    # PostgreSQL resolves UNION types pairwise. Include real builds before
    # combining the two projections with NULL build values.
    return (
        _lifecycle_rows(lifecycle)
        .union(changes, _lifecycle_rows(revocations), all=True)
        .order_by("-timestamp", "-id", "action", "target_uuid")
    )


def installation_history(tablet: Tablet, number: str | None):
    audit = AuditEvent.objects.filter(department_id=tablet.department_id).order_by()
    tablet_target = Q(target_type="tablet", target_uuid=tablet.pk)
    page = Paginator(_events(tablet, audit, tablet_target), 10).get_page(number)
    rows = list(page.object_list)
    ids = [row["target_uuid"] for row in rows if row["action"] == _ADOPTED]
    adoptions = (
        _adoptions(tablet, ids, audit.filter(tablet_target, action=_INITIATED)) if ids else {}
    )
    entries = []
    for row in rows:
        action = row["action"]
        if action == _ADOPTED:
            label = adoptions.get(row["target_uuid"], _INSTALLATION_LABELS[_ADOPTED])
        elif action in _TABLET_LABELS:
            label = _TABLET_LABELS[action]
        elif action == "change":
            label = _change_label(row)
        else:
            label = _INSTALLATION_LABELS[action]
        entries.append((row["timestamp"], label))
    return Page(entries, page.number, page.paginator)
