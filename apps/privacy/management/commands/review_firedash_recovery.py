# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Private, interactive review of restored authorization before public release."""

import json
import os
from getpass import getpass

from django.contrib.auth import authenticate
from django.contrib.auth.hashers import identify_hasher
from django.contrib.sessions.models import Session
from django.core.exceptions import PermissionDenied
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from django_otp.plugins.otp_totp.models import TOTPDevice

from apps.accounts.models import AccountSetupToken, AuthenticationThrottle
from apps.accounts.services import is_throttled, record_auth_failure, verify_totp
from apps.authorization.models import DepartmentMembership, StationAdminAssignment, SystemRole
from apps.authorization.services import revoke_department_admin, revoke_station_admin
from apps.file_library.models import CapacityReview
from apps.organizations.models import DepartmentAgreementReview
from apps.privacy.models import PrivacyAccessGrant, PrivacyPortalSession
from apps.report_transfer.models import ReportPortalSession, ReportTransfer
from apps.tablets.models import AdoptionInvitation, AdoptionRequest, AppInstallation, Tablet
from apps.tablets.services import revoke_installation

RECOVERY_REASON = "Authorization revoked during recovery review."


def label(*values):
    # Stored display labels may contain terminal escape sequences.
    return " / ".join(json.dumps(value) for value in values)


def authenticate_reviewer():
    account = getpass("Department administrator sign-in address: ").strip().casefold()
    password = getpass("Password: ")
    scope = AuthenticationThrottle.Scope.PASSWORD
    if not account or is_throttled(scope=scope, account=account, source_ip=None):
        return None
    actor = authenticate(username=account, password=password)
    if actor is None:
        record_auth_failure(scope=scope, account=account, source_ip=None)
        return None
    if not actor.mfa_enabled:
        return None
    scope = AuthenticationThrottle.Scope.MFA
    account = str(actor.pk)
    if is_throttled(scope=scope, account=account, source_ip=None):
        return None
    if verify_totp(user=actor, token=getpass("Current MFA code: ").strip()):
        return actor
    record_auth_failure(scope=scope, account=account, source_ip=None)
    return None


def temporary_access_counts():
    now = timezone.now()
    # These are residual candidates, so a nonzero result triggers a stop and
    # another preparation pass. Used/revoked/expired rows are retained as needed.
    queries = {
        "web sessions": Session.objects.filter(expire_date__gt=now),
        "account setup": AccountSetupToken.objects.filter(used_at__isnull=True, expires_at__gt=now),
        "agreement reviews": DepartmentAgreementReview.objects.filter(state="ACTIVE"),
        "capacity reviews": CapacityReview.objects.all(),
        "tablet invitations": AdoptionInvitation.objects.filter(
            revoked_at__isnull=True, expires_at__gt=now
        ),
        "tablet adoption": AdoptionRequest.objects.filter(
            expires_at__gt=now, completion_replay_invalidated_at__isnull=True
        ),
        "privacy links": PrivacyAccessGrant.objects.filter(
            expires_at__gt=now, revoked_at__isnull=True
        ),
        "privacy sessions": PrivacyPortalSession.objects.filter(revoked_at__isnull=True),
        "report access": ReportTransfer.objects.filter(revoked_at__isnull=True),
        "report sessions": ReportPortalSession.objects.all(),
    }
    return {name: rows.count() for name, rows in queries.items()}


def system_admin_usable(role):
    if not (role.active and role.user.is_active and role.user.mfa_enabled and role.confirmed_mfa):
        return False
    try:
        identify_hasher(role.user.password)
    except ValueError:
        return False
    return True


def revoke_selection(target, actor):
    if isinstance(target, DepartmentMembership):
        revoke_department_admin(actor=actor, membership=target)
    elif isinstance(target, StationAdminAssignment):
        revoke_station_admin(actor=actor, assignment=target)
    else:
        revoke_installation(actor=actor, installation=target, reason=RECOVERY_REASON)


class Command(BaseCommand):
    help = "Review and correct restored access on a private terminal before public release."

    def add_arguments(self, parser):
        parser.add_argument("--quiesced", action="store_true", required=True)

    def inventory(self):
        actions: dict[
            str, tuple[DepartmentMembership | StationAdminAssignment | AppInstallation, str]
        ] = {}
        usable_admins = 0

        def show(summary, target=None):
            if target is not None:
                number = str(len(actions) + 1)
                actions[number] = (target, summary)
                summary = f"{number}. {summary}"
            self.stdout.write(summary)

        self.stdout.write("System administrators (account lifecycle, password and enrolled MFA)")
        roles = (
            SystemRole.objects.select_related("user")
            .annotate(
                confirmed_mfa=Exists(
                    TOTPDevice.objects.filter(user=OuterRef("user_id"), confirmed=True)
                )
            )
            .order_by("user__display_name", "pk")
        )
        for role in roles:
            usable = system_admin_usable(role)
            usable_admins += int(usable)
            state = "usable" if usable else "unavailable"
            show(f"{label(role.user.display_name, str(role.user_id))} | {state}")

        self.stdout.write("Department administrator memberships")
        memberships = (
            DepartmentMembership.objects.exclude(status=DepartmentMembership.Status.REVOKED)
            .select_related("user", "department")
            .order_by("department__name", "user__display_name", "pk")
        )
        for membership in memberships:
            state = "active account" if membership.user.is_active else "disabled account"
            identity = label(
                membership.department.name, membership.user.display_name, str(membership.pk)
            )
            show(
                f"{identity}"
                f" | {membership.status}, {state}, department {membership.department.status}",
                membership,
            )

        self.stdout.write("Station administrator assignments")
        assignments = (
            StationAdminAssignment.objects.exclude(status=StationAdminAssignment.Status.REVOKED)
            .select_related("user", "station__department")
            .order_by("station__department__name", "station__name", "user__display_name", "pk")
        )
        for assignment in assignments:
            state = "active account" if assignment.user.is_active else "disabled account"
            station = assignment.station
            identity = label(
                station.department.name,
                station.name,
                assignment.user.display_name,
                str(assignment.pk),
            )
            station_state = "active" if station.active else "inactive"
            show(
                f"{identity} | {assignment.status}, {state}, station {station_state}, "
                f"department {station.department.status}",
                assignment,
            )

        self.stdout.write("Active tablets and current or historical installation authorization")
        current = (AppInstallation.Status.ACTIVE, AppInstallation.Status.STALE)
        installations = (
            AppInstallation.objects.filter(
                Q(tablet__active=True, tablet__status=Tablet.Status.ACTIVE) | Q(status__in=current)
            )
            .select_related("tablet__department")
            .order_by("tablet__department__name", "tablet_id", "pk")
        )
        for installation in installations:
            tablet = installation.tablet
            revoked = (
                f", revoked {installation.revoked_at.isoformat()}"
                if installation.revoked_at
                else ""
            )
            identity = label(
                tablet.department.name, tablet.display_name, str(installation.installation_uuid)
            )
            asset = tablet.status if tablet.active else f"{tablet.status}, disabled"
            show(
                f"{identity} | department {tablet.department.status}, tablet {asset}, "
                f"installation {installation.status}{revoked}, "
                f"lease ends {installation.authorization_valid_until.isoformat()}",
                installation if installation.status in current else None,
            )
        uninstalled = (
            Tablet.objects.filter(active=True, status=Tablet.Status.ACTIVE)
            .filter(~Exists(AppInstallation.objects.filter(tablet=OuterRef("pk"))))
            .select_related("department")
            .order_by("department__name", "display_name", "pk")
        )
        for tablet in uninstalled:
            identity = label(tablet.department.name, tablet.display_name, str(tablet.pk))
            show(f"{identity} | no installation")
        return actions, usable_admins

    def handle(self, *args, **options):
        if not os.isatty(0) or not os.isatty(1):
            raise CommandError("Use the Recovery Assistant on a private interactive terminal.")
        self.stdout.write("Compare this private inventory with your approved access records.")
        while True:
            actions, usable_admins = self.inventory()
            counts = temporary_access_counts()
            self.stdout.write("Temporary access remaining after preparation")
            self.stdout.write(", ".join(f"{name} {count}" for name, count in counts.items()))
            if any(counts.values()):
                self.stdout.write(
                    "Temporary access remains. Keep maintenance active and rerun recovery."
                )
                raise CommandError("Temporary access remains.")
            if not usable_admins:
                self.stdout.write(
                    "No usable system administrator was found. Keep maintenance active and select "
                    "another validated point or request supported account recovery before release."
                )
                raise CommandError("System administrator review failed.")
            self.stdout.write(
                "Choose a numbered entry to revoke it permanently using an authorized Department "
                "administrator's password and MFA. System-role changes and protected last "
                "Department administrator changes require supported administrator recovery. If "
                "one is needed, stop here and leave maintenance active."
            )
            choice = input("Enter an entry number, REVIEW COMPLETE, or Enter to stop: ").strip()
            if choice == "REVIEW COMPLETE":
                return
            if not choice:
                raise CommandError("Access review stopped.")
            if choice not in actions:
                self.stdout.write("Choose one of the displayed entries.")
                continue
            target, summary = actions[choice]
            self.stdout.write(f"Revoke the following access permanently? {summary}")
            if input("Enter REVOKE ACCESS, or press Enter to keep it: ").strip() != "REVOKE ACCESS":
                continue
            try:
                actor = authenticate_reviewer()
                if actor is None:
                    self.stdout.write("Authentication failed. No access changed.")
                    continue
                revoke_selection(target, actor)
            except (PermissionDenied, ValueError):
                self.stdout.write(
                    "The lifecycle rules refused this change. Check the Department authority "
                    "and whether a protected administrator would be removed. Stop if the "
                    "correction is required before release."
                )
                continue
            self.stdout.write("Access revoked. Compare the updated inventory before continuing.")
