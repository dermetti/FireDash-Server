# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import pytest
from django.db import IntegrityError

from apps.publications.manifests import _publication_scope_payload
from apps.publications.models import DatasetPublication, DatasetScopeState


@pytest.mark.django_db
def test_system_scope_has_no_tenant_owner_and_is_explicitly_canonical():
    scope = DatasetScopeState(scope_type="SYSTEM", dataset_type_code="test_system_dataset")
    scope.full_clean()
    scope.save()
    publication = DatasetPublication(
        scope_type="SYSTEM",
        dataset_type_code="test_system_dataset",
        scope_state=scope,
        version_number=1,
        schema_version=1,
        source_revision=1,
    )
    publication.full_clean(
        exclude={"created_by", "published_by", "build_summary", "change_summary"}
    )
    assert _publication_scope_payload(publication) == {"type": "SYSTEM"}


@pytest.mark.django_db
@pytest.mark.parametrize("scope_type", ["DEPARTMENT", "STATION"])
def test_invalid_owner_shapes_fail_closed(scope_type):
    # Database constraints cover bulk/raw writes; model validation covers the
    # registry and FK relationship checks used by normal service writes.
    with pytest.raises(IntegrityError):
        DatasetScopeState.objects.create(
            scope_type=scope_type,
            department_id=None,
            station_id=None,
            dataset_type_code="test_system_dataset",
        )
