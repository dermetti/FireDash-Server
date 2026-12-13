# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from urllib.parse import urlencode
from uuid import UUID

from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_http_methods

from apps.file_library.locking import lock_department_sources
from apps.personnel.forms import PersonCreateForm
from apps.personnel.services import PersonnelError, create_person
from apps.portal.views import _department_or_403
from apps.privacy.portal_versions import _digest
from apps.privacy.transfers import transfer_candidates, transfer_identity
from apps.privacy.types import DataScope
from apps.reference_data.forms import PhonebookEntryForm
from apps.reference_data.phonebook import find_entry_duplicate_candidates
from apps.reference_data.services import create_phonebook_entry
from apps.reference_data.views import _phonebook_form_values, _phonebook_proposed_entry

SALT = "privacy-operational-transfer-v1"


@login_required
@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
@sensitive_post_parameters()
@sensitive_variables()
def transfer(
    request: HttpRequest,
    department_id: UUID,
    kind: str,
    subject_id: UUID | None = None,
) -> HttpResponse:
    department = _department_or_403(request, department_id)
    scope = {"personnel": DataScope.PERSONNEL, "phonebook": DataScope.PHONEBOOK}.get(kind)
    if scope is None:
        raise Http404
    title = (
        "Aus Datenschutzportal übernehmen"
        if scope == DataScope.PERSONNEL
        else "Person aus Datenschutzportal zuordnen"
    )
    context = {"department": department, "title": title, "kind": kind}
    if subject_id is None:
        if request.method == "POST":
            return HttpResponse(status=405, headers={"Allow": "GET, HEAD"})
        candidates = transfer_candidates(actor=request.user, department=department, scope=scope)
        query = request.GET.get("q", "").strip()[:150]
        for word in query.split()[:8]:
            candidates = candidates.filter(
                Q(first_name__icontains=word)
                | Q(last_name__icontains=word)
                | Q(email__icontains=word)
                | Q(station__name__icontains=word)
                | Q(station__short_code__icontains=word)
            )
        page = Paginator(candidates, 50).get_page(request.GET.get("page"))
        return render(
            request,
            "privacy/transfer.html",
            context | {"page": page, "q": query, "page_query": urlencode({"q": query})},
        )

    with transaction.atomic():
        if request.method == "POST":
            lock_department_sources(department.pk)
        subject = get_object_or_404(
            transfer_candidates(actor=request.user, department=department, scope=scope),
            pk=subject_id,
        )
        station = subject.station if subject.station and subject.station.active else None
        identity = transfer_identity(subject, scope) | {
            "department": str(department.pk),
            "actor": str(request.user.pk),
            "scope": scope,
            "station": str(station.pk) if station else "",
        }
        token = signing.dumps(identity, salt=SALT)
        initial = {"first_name": subject.first_name, "last_name": subject.last_name}
        form: PersonCreateForm | PhonebookEntryForm
        if scope == DataScope.PERSONNEL:
            form = PersonCreateForm(
                request.POST or None,
                department=department,
                initial=initial | {"email": subject.email, "home_station": station},
            )
            form.fields["email"].disabled = True
        else:
            form = PhonebookEntryForm(
                request.POST or None,
                department=department,
                initial=initial | {"personal_email": subject.email, "station": station},
            )
            form.fields["personal_email"].disabled = True
        labels = {
            "first_name": "Vorname",
            "last_name": "Nachname",
            "email": "Dienstliche E-Mail-Adresse",
            "personal_email": "Dienstliche E-Mail-Adresse",
            "home_station": "Stammwache",
            "personnel_number": "Personalnummer",
            "incident_commander_eligible": "Berichtsfunktion zuweisen",
            "station": "Wache",
            "phone_number": "Telefonnummer",
            "function": "Funktion",
            "organization_unit": "Organisationseinheit",
        }
        for name, field in form.fields.items():
            field.label = labels[name]
            field.error_messages.update(
                required="Füllen Sie dieses Feld aus.",
                invalid="Prüfen Sie Ihre Eingabe.",
                invalid_choice="Wählen Sie einen verfügbaren Eintrag.",
                max_length="Die Eingabe ist zu lang.",
            )
        form.fields[
            "personal_email" if scope == DataScope.PHONEBOOK else "email"
        ].help_text = "Die Adresse stammt aus der ausgewählten Datenschutzidentität."
        duplicates = []
        duplicate_token = None
        if request.method == "POST" and form.is_valid():
            try:
                if (
                    signing.loads(request.POST.get("presentation", ""), salt=SALT, max_age=1800)
                    != identity
                ):
                    raise ValidationError(
                        "Die Angaben haben sich geändert. Prüfen Sie die Auswahl erneut."
                    )
                if isinstance(form, PersonCreateForm):
                    create_person(
                        actor=request.user,
                        department=department,
                        portal_subject_id=subject.pk,
                        **form.cleaned_data,
                    )
                else:
                    values = _phonebook_form_values(form)
                    proposal = _phonebook_proposed_entry(department=department, values=values)
                    duplicates = find_entry_duplicate_candidates(
                        entry=proposal, department=department
                    )
                    if duplicates:
                        evidence = {
                            "identity": identity,
                            "duplicates": _digest(
                                [
                                    [
                                        str(pair.second.id),
                                        pair.first_fingerprint,
                                        pair.second_fingerprint,
                                    ]
                                    for pair in duplicates
                                ]
                            ),
                        }
                        duplicate_token = signing.dumps(evidence, salt=SALT)
                        supplied = request.POST.get("duplicate_review", "")
                        if (
                            not supplied
                            or signing.loads(supplied, salt=SALT, max_age=1800) != evidence
                        ):
                            raise ValidationError(
                                "Es gibt ähnliche Telefonbucheinträge. "
                                "Prüfen Sie, ob ein weiterer Eintrag erforderlich ist."
                            )
                    create_phonebook_entry(
                        actor=request.user,
                        department=department,
                        portal_subject_id=subject.pk,
                        **values,
                    )
            except signing.BadSignature:
                form.add_error(
                    None,
                    "Die Auswahl ist abgelaufen. Prüfen und bestätigen Sie die Angaben erneut.",
                )
            except (ValidationError, PersonnelError) as error:
                form.add_error(None, error if isinstance(error, ValidationError) else str(error))
            else:
                return redirect(
                    "personnel-list"
                    if scope == DataScope.PERSONNEL
                    else "reference-data-phonebook",
                    department.id,
                )
        return render(
            request,
            "privacy/transfer.html",
            context
            | {
                "form": form,
                "subject": subject,
                "presentation": token,
                "duplicates": duplicates,
                "duplicate_review": duplicate_token,
            },
        )
