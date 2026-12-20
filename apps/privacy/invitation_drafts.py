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
from apps.authorization.services import require_department_admin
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


def _login(request, department, policy):
    if not policy.portal_enabled:
        raise PermissionDenied
    login, actor = lock_live_login(request)
    key = login.session_key
    owner = fingerprint("invitation-owner", key, str(actor.pk), str(department.pk))
    storage = _prefix(key) + owner[:19]
    return login, owner, storage


def lock_live_login(request):
    if type(request.session) is not SessionStore:
        raise PermissionDenied
    key = request.session.session_key
    if not key or len(key) != 32 or not key.isalnum():
        raise PermissionDenied
    login = Session.objects.select_for_update().filter(pk=key).first()
    if not login or login.expire_date <= timezone.now():
        raise PermissionDenied
    persisted = login.get_decoded()
    actor = User.objects.filter(pk=request.user.pk, is_active=True).first()
    if (
        not actor
        or persisted.get(SESSION_KEY) != str(actor.pk)
        or persisted.get(BACKEND_SESSION_KEY) != request.session.get(BACKEND_SESSION_KEY)
        or not constant_time_compare(
            persisted.get(HASH_SESSION_KEY, ""), actor.get_session_auth_hash()
        )
    ):
        raise PermissionDenied
    return login, actor


@transaction.atomic
def check_download(request, department):
    require_department_admin(request.user, department)
    _login(request, department, _read_policy(department))


@contextmanager
def locked_draft(request, department, *, mutate=False):
    """For reads release both session locks before planning or rendering."""
    with transaction.atomic():
        if mutate:
            department = _lock_inventory_department(request.user, department)
        else:
            require_department_admin(request.user, department)
        policy = _read_policy(department, lock=mutate)
        login, owner, storage = _login(request, department, policy)
        record = Session.objects.select_for_update().filter(pk=storage).first()
        now = timezone.now()
        live = record and record.expire_date > now
        if record and live:
            try:
                draft = signing.loads(record.session_data, salt=SALT + owner)
            except signing.BadSignature:
                raise PermissionDenied from None
        else:
            draft = {"items": [], "revision": uuid4().hex}
        if mutate:
            if request.POST.get("revision") != draft["revision"]:
                raise ValidationError(STALE)
            yield draft, department, policy
        now = timezone.now()
        if login.expire_date <= now:
            raise PermissionDenied
        if record and live and record.expire_date <= now:
            raise ValidationError(STALE)
        expiry = min(login.expire_date, now + timedelta(hours=2))
        if live and not mutate:
            Session.objects.filter(pk=storage).update(expire_date=expiry)
        else:
            Session(
                session_key=storage,
                session_data=signing.dumps(draft, salt=SALT + owner, compress=True),
                expire_date=expiry,
            ).save(force_insert=record is None, force_update=record is not None)
    if not mutate:
        yield draft, department, policy
