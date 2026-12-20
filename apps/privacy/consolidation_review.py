# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Read-only comparison and direction-bound review of a canonical pair."""

import json
from uuid import UUID

from django.contrib import messages
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.db.models import Case, F, Func, JSONField, Q, TextField, Value, When
from django.db.models.functions import Cast
from django.http import HttpResponse
from django.shortcuts import redirect, render

from apps.accounts.reauth import require_recent_reauthentication
from apps.personnel.models import Person
from apps.privacy.access import eligible, fingerprint
from apps.privacy.decisions import _applicable_scope_state, _family_projection_events
from apps.privacy.identities import (
    _lock_consolidation_family,
    _open_duplicate_reviews,
    consolidate_privacy_subjects,
    consolidation_evidence,
    reject_subject_duplicate,
)
from apps.privacy.invitation_drafts import lock_live_login
from apps.privacy.invitation_planning import identity_stamp
from apps.privacy.models import (
    EffectiveConsent,
    EffectiveScopeConsent,
    IdentityReconciliation,
    NoOperationalNeed,
    OperationalCleanup,
    PrivacyDeclaration,
    PrivacySubject,
)
from apps.privacy.overview import PrivacyOverview, RowKind
from apps.privacy.overview_forms import DuplicateConfirmation
from apps.privacy.portal_versions import _latest_scope_metadata
from apps.privacy.reconciliation import _lock_inventory_department
from apps.privacy.types import ConsentState, DataScope, DeclarationKind
from apps.reference_data.models import PhonebookEntry

STALE = "Merkmale der Dublette haben sich geändert – bitte erneut vergleichen."
BLOCKED = "Klären Sie den Konflikt der beiden aktiven Personaldatensätze vor dem Zusammenführen."


def _individual_purposes(pair, blocks, winners, cards):
    # A submission records the published block. A standalone withdrawal
    # records the original grant block at the withdrawal event's position.
    # Only continuous publication preserves the same applicability start.
    start = Func(
        F("event__declaration__evidence_snapshot"),
        Value("decisions"),
        Cast(F("event__position") - 1, TextField()),
        Value("block"),
        Value("applicable_since"),
        function="jsonb_extract_path",
        output_field=JSONField(),
    )
    projections = list(
        EffectiveConsent.objects.filter(subject_id__in=pair)
        .order_by("pk")
        .annotate(window=Case(When(event__scopes=[], then=start)))
        .values_list(
            "subject_id", "event_id", "event__kind", "window", "definition_id", "purpose_revision"
        )
    )
    current = {
        (UUID(block["definition_id"]), block["purpose_revision"]): (position, block)
        for position, block in enumerate(blocks, 1)
        if not block["scopes"]
    }
    by_subject = {}
    historical = dict.fromkeys(pair, 0)
    for owner, event_id, event_kind, window, definition, revision in projections:
        if window is not None:
            by_subject[owner, definition, revision, window] = (event_id, event_kind)
            historical[owner] += 1
    outcomes = []
    for key, (position, block) in current.items():
        winner = winners.get(key)
        decisions = []
        result = None
        for owner in pair:
            decision = by_subject.get((owner, *key, block["applicable_since"]))
            kind = None
            if decision:
                event_id, kind = decision
                historical[owner] -= 1
                if winner and event_id == winner.pk:
                    result = kind
            decisions.append(kind)
        label = f"{position}. {block['title']} · Zweckrevision {key[1]}"
        outcomes.append((label, result))
        for card, kind in zip(cards, decisions, strict=True):
            card.setdefault("individual", []).append((label, kind, decisions[0] != decisions[1]))
    for card in cards:
        card["historical"] = historical[card["subject"].pk]
    # Keep the existing binding to immutable events and the published form.
    return [(owner, event_id) for owner, event_id, *_ in projections], outcomes


def _comparison(request, department, pair, review):
    # Final validation needs a fresh policy and publication after acquiring
    # the source lock, independent of the request-local navigation snapshot.
    inventory = PrivacyOverview(actor=request.user, department=department)
    inventory.publication = _latest_scope_metadata(department.pk, include_titles=True)
    evidence, same_name, shared = consolidation_evidence(
        actor=request.user, department=department, first_id=pair[0], second_id=pair[1]
    )
    family = list(
        PrivacySubject.objects.filter(department=department)
        .filter(Q(pk__in=pair) | Q(merged_into_id__in=pair))
        .select_related("station")
        .order_by("pk")
    )
    roots = {s.pk: s for s in family if s.pk in pair}
    members = {s.pk: s.merged_into_id or s.pk for s in family}
    people = list(
        Person.objects.filter(department=department, privacy_subject_id__in=members)
        .order_by("pk")
        .values(
            "pk",
            "privacy_subject_id",
            "first_name",
            "last_name",
            "display_name",
            "email",
            "incident_commander_eligible",
            "active",
            "lifecycle_status",
        )
    )
    phones = list(
        PhonebookEntry.objects.filter(department=department, privacy_subject_id__in=members)
        .order_by("pk")
        .values(
            "pk",
            "privacy_subject_id",
            "first_name",
            "last_name",
            "personal_email",
            "organization_unit",
            "station_id",
            "function",
        )
    )
    declarations = list(
        PrivacyDeclaration.objects.filter(department=department, subject_id__in=members)
        .order_by("pk")
        .values_list("pk", "subject_id", "kind", "evidence_digest")
    )
    rows = {
        r["id"]: inventory.row(r)
        for r in inventory.branch(RowKind.SUBJECT).filter(pk__in=pair).values()
    }
    if set(rows) != set(pair) or any(s.closed_at for s in family):
        raise ValidationError(STALE)
    cards = []
    for pk in pair:
        subject = roots[pk]
        cards.append(
            dict(
                subject=subject,
                row=rows[pk],
                access="Entzogen"
                if subject.access_revoked_at
                else "Zugangsberechtigt"
                if eligible(subject, department, inventory.policy)
                else "Kein aktiver Zugang",
                retired=[s for s in family if s.merged_into_id == pk],
                people=[p for p in people if members[p["privacy_subject_id"]] == pk],
                phones=[p for p in phones if members[p["privacy_subject_id"]] == pk],
                submitted=sum(
                    members[owner] == pk and kind == DeclarationKind.SUBMISSION
                    for _, owner, kind, _ in declarations
                ),
            )
        )
    purposes, scopes = _family_projection_events(pair, inventory.blocks)
    projections, individual = _individual_purposes(pair, inventory.blocks, purposes, cards)
    outcomes = []
    for scope in DataScope:
        event = scopes.get(scope)
        state = (
            _applicable_scope_state(event, scope, inventory.blocks)
            if event
            else ConsentState.UNDECIDED
        )
        outcomes.append((scope, event.kind if state == ConsentState.DECLINED else state))
    cleanup = list(
        OperationalCleanup.objects.filter(subject_id__in=members)
        .order_by("pk")
        .values_list("pk", "subject_id", "scope", "status", "target_id")
    )
    reviews = list(
        _open_duplicate_reviews(department)
        .filter(Q(first_id__in=members) | Q(second_id__in=members))
        .order_by("pk")
        .values_list("pk", "identity_fingerprint")
    )
    dismissals = list(
        NoOperationalNeed.objects.filter(subject_id__in=members)
        .order_by("pk")
        .values_list("subject_id", "scope", "consent_event_marker")
    )
    state_data = [
        dismissals,
        pair,
        evidence,
        review.pk if review else None,
        review.identity_fingerprint if review else None,
        [(identity_stamp(s), str(s.station or "")) for s in family],
        [
            (
                card["access"],
                card["row"].stations,
                [(status.label, status.context) for status in card["row"].scopes],
            )
            for card in cards
        ],
        people,
        phones,
        declarations,
        outcomes,
        inventory.publication.pk if inventory.publication else None,
        sorted(e.pk for e in purposes.values()),
        projections,
        list(
            EffectiveScopeConsent.objects.filter(subject_id__in=pair)
            .order_by("pk")
            .values_list("subject_id", "scope", "event_id")
        ),
        cleanup,
        reviews,
        inventory.policy.portal_enabled,
        inventory.expected,
        list(
            IdentityReconciliation.objects.filter(department=department, subject_id__in=members)
            .order_by("pk")
            .values_list("pk", "status", "identity_fingerprint", "conflict")
        ),
    ]
    # Only the stage marker or chosen UUID is signed into the form. Keep
    # the state, including addresses and the login key, on the server.
    salt = fingerprint(
        "consolidation-review",
        str(request.user.pk),
        request.session.session_key,
        str(department.pk),
        json.dumps(state_data, cls=DjangoJSONEncoder, sort_keys=True),
    )
    return dict(
        cards=cards,
        same_name=same_name,
        shared=shared,
        cleanup=cleanup,
        dismissals=dismissals,
        outcomes=outcomes,
        individual=individual,
        blocked=sum(p["active"] for p in people) > 1,
        evidence=evidence,
    ), salt


def _verify(request, salt, expected):
    try:
        if signing.loads(request.POST.get("review_token", ""), salt=salt, max_age=900) != expected:
            raise ValidationError(STALE)
    except signing.BadSignature:
        raise ValidationError(STALE) from None


@transaction.atomic
def _finish(request, department, pair, review, survivor, url):
    department = _lock_inventory_department(request.user, department)
    _lock_consolidation_family(department, pair)
    login, _ = lock_live_login(request)
    if login.get_decoded().get("recent_reauthentication_at") != request.session.get(
        "recent_reauthentication_at"
    ):
        raise ValidationError(STALE)
    if review:
        review = (
            _open_duplicate_reviews(department)
            .filter(pk=review.pk, first_id=pair[0], second_id=pair[1])
            .first()
        )
        if not review:
            raise ValidationError(STALE)
    current, salt = _comparison(request, department, pair, review)
    _verify(request, salt, survivor)
    if current["blocked"] or current["evidence"] != request.POST.get("expected_fingerprint"):
        raise ValidationError(STALE)
    require_recent_reauthentication(request, return_url=url)
    target = next(pk for pk in pair if str(pk) == survivor)
    return consolidate_privacy_subjects(
        actor=request.user,
        department=department,
        survivor_id=target,
        source_id=next(pk for pk in pair if pk != target),
        expected_fingerprint=current["evidence"],
        confirm=True,
    )


def compare_identities(request, department, first, second, review, url, back) -> HttpResponse:
    pair = (first, second)
    post = request.POST if request.method == "POST" else None
    try:
        context, salt = _comparison(request, department, pair, review)
        cards = context["cards"]
        form = DuplicateConfirmation(
            post,
            choices=[
                (str(c["subject"].pk), f"{c['row'].name} · {c['subject'].email or 'Keine Adresse'}")
                for c in cards
            ],
            initial={"expected_fingerprint": context["evidence"]},
        )
        context.update(
            department=department,
            form=form,
            review=review,
            action_url=url,
            back=back,
            review_token=signing.dumps("compare", salt=salt),
        )
        if review and review.identity_fingerprint != context["evidence"]:
            context["outdated"] = True
        if post is not None and form.is_valid():
            action = form.cleaned_data["action"]
            survivor = form.cleaned_data["survivor"]
            if (
                context.get("outdated")
                or form.cleaned_data["expected_fingerprint"] != context["evidence"]
            ):
                raise ValidationError(STALE)
            if any(
                len(post.getlist(key)) > 1
                for key in ("action", "confirm", "survivor", "review_token", "expected_fingerprint")
            ):
                raise ValidationError(STALE)
            if action == "consolidate":
                if post.get("confirm") != "on":
                    raise ValidationError(STALE)
                _verify(request, salt, survivor)
                require_recent_reauthentication(request, return_url=url)
                result = _finish(request, department, pair, review, survivor, url)
                messages.success(request, "Datenschutzidentitäten zusammengeführt.")
                return redirect("privacy-matching-detail", department.pk, "subject", result.pk)
            _verify(request, salt, "compare")
            if action == "reject":
                if not review:
                    raise ValidationError(STALE)
                reject_subject_duplicate(
                    actor=request.user,
                    department=department,
                    review_id=review.pk,
                    expected_fingerprint=context["evidence"],
                )
                messages.success(request, "Dublettenprüfung abgelehnt.")
                return redirect(back)
            if context["blocked"]:
                raise ValidationError(BLOCKED)
            require_recent_reauthentication(request, return_url=url)
            kept, removed = cards if str(first) == survivor else reversed(cards)
            context.update(
                kept=kept, removed=removed, review_token=signing.dumps(survivor, salt=salt)
            )
    except ValidationError as error:
        messages.error(request, BLOCKED if BLOCKED in error.messages else STALE)
        return redirect(url if post is not None else back)
    return render(request, "privacy/consolidation.html", context)
