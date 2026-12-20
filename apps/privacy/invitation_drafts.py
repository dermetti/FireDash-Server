# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Isolated signed records in django_session. Always lock department before login."""

from contextlib import contextmanager
from datetime import timedelta
from uuid import uuid4

from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY, SESSION_KEY, logout
from django.contrib.sessions.backends.db import SessionStore
from django.contrib.sessions.models import Session
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import constant_time_compare

from apps.accounts.models import User
from apps.privacy.access import fingerprint
from apps.privacy.reconciliation import _lock_inventory_department
from apps.privacy.services import _read_policy

STALE = "Der Entwurf ist veraltet oder abgelaufen. Bitte laden Sie die Seite neu."
SALT = "privacy.invitation.draft.v1"


def _prefix(key):
    # Django generates 32 alphanumeric characters. Reserve a disjoint namespace.
    return "iv:" + fingerprint("invitation-login", key)[:18]


@transaction.atomic
def logout_with_drafts(request):
    key = request.session.session_key
    if key and Session.objects.select_for_update().filter(pk=key).exists():
        Session.objects.filter(session_key__startswith=_prefix(key)).delete()
    logout(request)


def advance(draft):
    # An unpredictable revision also separates generations after clear/expiry.
    draft["revision"] = uuid4().hex
    draft.pop("preview", None)
    draft.pop("csv", None)


@contextmanager
def locked_draft(request, department, *, mutate=False):
    with transaction.atomic():
        department = _lock_inventory_department(request.user, department)
        policy = _read_policy(department, lock=True)
        if not policy.portal_enabled or type(request.session) is not SessionStore:
            raise PermissionDenied
        key = request.session.session_key
        if not key or len(key) != 32 or not key.isalnum():
            raise PermissionDenied
        login = Session.objects.select_for_update().filter(pk=key).first()
        if not login or login.expire_date <= timezone.now():
            raise PermissionDenied
        persisted = login.get_decoded()
        actor = User.objects.get(pk=request.user.pk, is_active=True)
        if (
            persisted.get(SESSION_KEY) != str(actor.pk)
            or persisted.get(BACKEND_SESSION_KEY) != request.session.get(BACKEND_SESSION_KEY)
            or not constant_time_compare(
                persisted.get(HASH_SESSION_KEY, ""), actor.get_session_auth_hash()
            )
        ):
            raise PermissionDenied
        owner = fingerprint("invitation-owner", key, str(actor.pk), str(department.pk))
        storage = _prefix(key) + owner[:19]
        record = Session.objects.select_for_update().filter(pk=storage).first()
        now = timezone.now()
        if record and record.expire_date > now:
            try:
                draft = signing.loads(record.session_data, salt=SALT + owner)
            except signing.BadSignature:
                raise PermissionDenied from None
        else:
            draft = {"items": [], "revision": uuid4().hex}
        if mutate and request.POST.get("revision") != draft["revision"]:
            raise ValidationError(STALE)
        yield draft, department, policy
        now = timezone.now()
        if login.expire_date <= now:
            raise PermissionDenied
        Session(
            session_key=storage,
            session_data=signing.dumps(draft, salt=SALT + owner, compress=True),
            expire_date=min(login.expire_date, now + timedelta(hours=2)),
        ).save(force_insert=record is None, force_update=record is not None)
