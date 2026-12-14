# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import pytest

# ruff: noqa: F811
from apps.portal.overview import _publication_attention
from apps.publications.builders import build_source_payload, source_fingerprint_for_payload
from apps.publications.models import DatasetScopeState, PublicationJob
from apps.publications.registry import get_dataset_definition
from apps.publications.restore import scopes_with_eligible_predecessor
from apps.publications.services import (
    PublicationError,
    delete_publication,
    publish_publication,
    request_rebuild,
    rollback_publication,
)
from apps.publications.state import (
    CURRENT,
    NEEDS_REBUILD,
    dataset_publication_summaries,
    scope_operational_states_for_scopes,
)
from apps.publications.tests.test_history_queries import (  # noqa: F401
    _publication,
    publication_ui_context,
)
from apps.publications.views import _filtered_scope_queryset, _scope_history_context

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("old_state", ["STAGED", "BUILDING", "READY_FOR_REVIEW"])
def test_obsolete_schema_does_not_block_current_successor(publication_ui_context, old_state):
    actor, _, department, _, station = publication_ui_context
    code = "station_personnel"
    scope, _ = DatasetScopeState.objects.get_or_create(
        department=department, station=station, dataset_type_code=code, scope_type="STATION"
    )
    fingerprint = "b" * 64
    old = _publication(
        department=department,
        scope=scope,
        version_number=1,
        status="PUBLISHED",
        schema_version=1,
        source_fingerprint=fingerprint,
    )
    pending = _publication(
        department=department,
        scope=scope,
        version_number=2,
        status=old_state,
        schema_version=1,
        source_fingerprint=fingerprint,
    )
    job = None
    if old_state != "READY_FOR_REVIEW":
        job = PublicationJob.objects.create(
            department=department,
            station=station,
            scope_type="STATION",
            scope_state=scope,
            dataset_type_code=code,
            build_publication=pending,
            source_revision=1,
            status="PENDING" if old_state == "STAGED" else "RUNNING",
        )
    else:
        scope.latest_built_publication = pending
        with pytest.raises(PublicationError, match="schema changed"):
            publish_publication(actor=actor, publication=pending)
    scope.current_published_publication = old
    scope.current_source_fingerprint = fingerprint
    scope.save()
    assert scope_operational_states_for_scopes([scope])[0]["state"] == NEEDS_REBUILD
    assert dataset_publication_summaries(department)[code]["state"] == NEEDS_REBUILD
    assert any("Changes not published" in item.text for item in _publication_attention(department))
    assert (
        not _filtered_scope_queryset(
            department,
            "current",
            scope_mode="all",
        )
        .filter(pk=scope.pk)
        .exists()
    )

    request_rebuild(actor=actor, department=department, station=station, dataset_type_code=code)
    pending.refresh_from_db()
    assert pending.status == ("REJECTED" if old_state == "READY_FOR_REVIEW" else "OBSOLETE")
    if job is not None:
        job.refresh_from_db()
        assert job.status == PublicationJob.Status.OBSOLETE
    successor = PublicationJob.objects.get(scope_state=scope, status="PENDING").build_publication
    assert successor and successor.schema_version == 2
    old.refresh_from_db()
    assert old.status == "PUBLISHED" and old.artifact_sha256 == "a" * 64


def test_historical_schema_cannot_be_activated_or_used_for_deletion(publication_ui_context):
    actor, _, department, _, station = publication_ui_context
    scope, _ = DatasetScopeState.objects.get_or_create(
        department=department,
        station=station,
        dataset_type_code="station_personnel",
        scope_type="STATION",
    )
    fingerprint = "b" * 64
    old = _publication(
        department=department,
        scope=scope,
        version_number=1,
        status="PUBLISHED",
        schema_version=1,
        source_fingerprint=fingerprint,
    )
    scope.current_published_publication = old
    scope.current_source_fingerprint = fingerprint
    scope.save()
    snapshot = build_source_payload(
        definition=get_dataset_definition("station_personnel"),
        department=department,
        station=station,
    )
    current = _publication(
        department=department,
        scope=scope,
        version_number=2,
        status="READY_FOR_REVIEW",
        source_fingerprint=source_fingerprint_for_payload(snapshot),
        source_snapshot=snapshot,
    )
    publish_publication(actor=actor, publication=current)
    scope.refresh_from_db()
    assert scope_operational_states_for_scopes([scope])[0]["state"] == CURRENT
    assert (
        _filtered_scope_queryset(
            department,
            "current",
            scope_mode="all",
        )
        .filter(pk=scope.pk)
        .exists()
    )
    assert scope.id not in scopes_with_eligible_predecessor([scope.id])
    old.refresh_from_db()
    with pytest.raises(PublicationError, match="legacy personnel format"):
        rollback_publication(actor=actor, publication=old)
    with pytest.raises(PublicationError, match="new successor"):
        delete_publication(actor=actor, publication=current)
    scope.refresh_from_db()
    history = _scope_history_context(scope, 1)
    rows = {row.pk: row for row in history["history_page"]}
    assert rows[old.pk].delivery_available
    assert not rows[old.pk].can_rollback
    assert not rows[current.pk].can_delete_active
    assert scope.current_published_publication_id == current.pk
    assert old.artifact_sha256 == "a" * 64
