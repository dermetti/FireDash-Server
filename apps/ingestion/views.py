# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

# ruff: noqa: E501
import json
import unicodedata
from typing import Any, cast

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.forms import ChoiceField, ModelChoiceField
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from apps.authorization.services import require_department_admin, require_system_admin
from apps.ingestion.forms import (
    DangerousGoodsUploadForm,
    FirePlanCoordinateReviewForm,
    ImportUploadForm,
    StationVehicleResolutionForm,
)
from apps.ingestion.models import ImportBatch
from apps.ingestion.parsers import ImportValidationError
from apps.ingestion.services import (
    ImportError,
    apply_dangerous_goods_preview,
    apply_preview,
    approve_all_review_decisions,
    cancel_preview,
    create_dangerous_goods_preview,
    create_preview,
    personnel_preview_rows,
    phonebook_review_context,
    review_context,
    set_personnel_home_station_resolution,
    set_phonebook_reconciliation,
    set_review_coordinates,
    set_review_decision,
    set_station_vehicle_resolution,
)
from apps.organizations.models import Department, Station
from apps.privacy.services import portal_is_enabled
from apps.publications.models import DatasetScopeState, DatasetSourceRevision


def _department(request: HttpRequest, department_id) -> Department:
    department = get_object_or_404(Department, pk=department_id)
    require_department_admin(request.user, department)
    return department


def _dangerous_goods_context() -> dict[str, Any]:
    scope = (
        DatasetScopeState.objects.filter(
            scope_type="SYSTEM",
            department__isnull=True,
            station__isnull=True,
            dataset_type_code="dangerous_goods",
        )
        .select_related("current_published_publication", "latest_built_publication")
        .first()
    )
    source = None
    document: dict[str, Any] = {}
    if scope is not None and scope.source_revision:
        source = DatasetSourceRevision.objects.filter(
            scope_state=scope, source_revision=scope.source_revision
        ).first()
    if source is not None:
        try:
            document = json.loads(bytes(source.plaintext).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):  # Retained sources were validated.
            document = {}
    metadata = document.get("metadata", {}) if isinstance(document.get("metadata"), dict) else {}
    goods = document.get("goods", []) if isinstance(document.get("goods"), list) else []
    languages = sorted(
        {
            language
            for good in goods
            if isinstance(good, dict) and isinstance(good.get("names"), dict)
            for language in good["names"].get("official", {})
            if isinstance(language, str)
        }
    )
    sources = document.get("sources", []) if isinstance(document.get("sources"), list) else []
    source_by_id = {item.get("id"): item for item in sources if isinstance(item, dict)}
    bam, ericards = source_by_id.get("bam", {}), source_by_id.get("ericards", {})
    return {
        "scope": scope,
        "source": source,
        "dangerous_goods_document": document,
        "dangerous_goods": {
            "adr_edition": metadata.get("adr_edition") or bam.get("edition") or "—",
            "goods_count": len(goods),
            "eri_card_count": len(document.get("eri_cards", {}))
            if isinstance(document.get("eri_cards"), dict)
            else 0,
            "eri_default_count": len(document.get("eri_defaults", {}))
            if isinstance(document.get("eri_defaults"), dict)
            else 0,
            "languages": languages,
            "ericards_version": metadata.get("ericards_version") or ericards.get("version") or "—",
            "ericards_date": metadata.get("ericards_database_date")
            or ericards.get("database_date")
            or "—",
        },
    }


def _dangerous_goods_preview_details(document: dict[str, Any]) -> dict[str, Any]:
    metadata = document.get("metadata", {}) if isinstance(document.get("metadata"), dict) else {}
    goods = document.get("goods", []) if isinstance(document.get("goods"), list) else []
    sources = document.get("sources", []) if isinstance(document.get("sources"), list) else []
    source_by_id = {item.get("id"): item for item in sources if isinstance(item, dict)}
    bam, ericards = source_by_id.get("bam", {}), source_by_id.get("ericards", {})
    return {
        "languages": sorted(
            {
                language
                for good in goods
                if isinstance(good, dict) and isinstance(good.get("names"), dict)
                for language in good["names"].get("official", {})
                if isinstance(language, str)
            }
        ),
        "eri_default_count": len(document.get("eri_defaults", {}))
        if isinstance(document.get("eri_defaults"), dict)
        else 0,
        "adr_edition": metadata.get("adr_edition") or bam.get("edition") or "—",
        "ericards_version": metadata.get("ericards_version") or ericards.get("version") or "—",
        "ericards_date": metadata.get("ericards_database_date")
        or ericards.get("database_date")
        or "—",
    }


@login_required
@require_http_methods(["GET"])
def dangerous_goods(request: HttpRequest) -> HttpResponse:
    require_system_admin(request.user)
    return render(
        request,
        "ingestion/dangerous_goods.html",
        _dangerous_goods_context(),
    )


@login_required
@require_http_methods(["GET", "POST"])
def dangerous_goods_modal(request: HttpRequest) -> HttpResponse:
    require_system_admin(request.user)
    context = _dangerous_goods_context()
    if request.method == "GET":
        return render(
            request,
            "ingestion/_dangerous_goods_modal.html",
            context | {"form": DangerousGoodsUploadForm()},
        )
    form = DangerousGoodsUploadForm(request.POST, request.FILES)
    if not form.is_valid():
        return render(
            request, "ingestion/_dangerous_goods_modal.html", context | {"form": form}, status=400
        )
    uploaded = form.cleaned_data["source"]
    payload = uploaded.read()
    batch = create_dangerous_goods_preview(
        actor=request.user, filename=uploaded.name, payload=payload
    )
    current = context["source"]
    return render(
        request,
        "ingestion/_dangerous_goods_modal.html",
        context
        | {
            "form": form,
            "batch": batch,
            "is_noop": bool(current and current.sha256 == batch.upload_sha256),
            "preview_details": _dangerous_goods_preview_details(json.loads(payload.decode("utf-8")))
            if batch.status == ImportBatch.Status.PREVIEW_READY
            else {},
        },
        status=400 if batch.status == ImportBatch.Status.INVALID else 200,
    )


@login_required
@require_http_methods(["POST"])
def dangerous_goods_apply(request: HttpRequest, batch_id) -> HttpResponse:
    require_system_admin(request.user)
    try:
        batch = apply_dangerous_goods_preview(actor=request.user, batch_id=batch_id)
    except ImportError as error:
        batch = get_object_or_404(
            ImportBatch,
            pk=batch_id,
            department__isnull=True,
            domain=ImportBatch.Domain.DANGEROUS_GOODS,
        )
        context = _dangerous_goods_context()
        return render(
            request,
            "ingestion/_dangerous_goods_modal.html",
            context | {"batch": batch, "modal_error": str(error)},
            status=409,
        )
    messages.success(request, "Dangerous-goods source applied. Publication has been scheduled.")
    if request.headers.get("HX-Request") == "true":
        response = HttpResponse("")
        response["HX-Trigger"] = (
            '{"dangerous-goods-modal-close": {}, "dangerous-goods-status-refresh": {}}'
        )
        return response
    return redirect("ingestion-dangerous-goods")


def _dg_normalize(value: str) -> str:
    value = "".join(
        ch for ch in unicodedata.normalize("NFKD", value) if not unicodedata.combining(ch)
    )
    return " ".join("".join(ch if ch.isalnum() else " " for ch in value.casefold()).split())


def _dg_placards(placards: list[Any]) -> list[str]:
    rendered = []
    for placard in placards:
        if isinstance(placard, str):
            rendered.append(placard)
        elif isinstance(placard, dict) and placard.get("kind") == "conditional":
            rendered.append(f"bedingt: {placard.get('code')}")
        elif isinstance(placard, dict) and placard.get("kind") == "variable":
            rendered.append(
                "variabel: "
                + ", ".join(placard["candidate_codes"])
                + f" ({placard['selection_basis']})"
            )
        elif isinstance(placard, dict) and placard.get("kind") == "none":
            rendered.append("keine")
        elif isinstance(placard, dict) and placard.get("kind") == "reference":
            rendered.append(f"Verweis: {placard['reference']}")
    return rendered


def _dg_matches(document: dict[str, Any], query: str) -> list[dict[str, Any]]:
    normalized = _dg_normalize(query)
    digits = "".join(ch for ch in query if ch.isdigit())
    results = []
    for good in document.get("goods", []):
        names = good.get("names", {}) if isinstance(good, dict) else {}
        official = names.get("official", {}) if isinstance(names, dict) else {}
        aliases = names.get("aliases", {}) if isinstance(names, dict) else {}
        values = list(official.values()) + [item for items in aliases.values() for item in items]
        un_number = str(good.get("un_number", ""))
        if not (
            (digits and un_number == digits.zfill(4))
            or any(normalized in _dg_normalize(str(value)) for value in values)
        ):
            continue
        result = dict(good)
        eri_default = document.get("eri_defaults", {}).get(un_number)
        eri_codes = good.get("eri", []) or ([eri_default] if eri_default else [])
        result["inspection_eri_default"] = eri_default
        result["inspection_eri_cards"] = [
            (code, document.get("eri_cards", {}).get(code, [])) for code in eri_codes
        ]
        result["inspection_placards"] = _dg_placards(
            (good.get("adr", {}) or {}).get("placards", [])
        )
        result["inspection_aliases"] = [alias for items in aliases.values() for alias in items]
        result["inspection_title"] = (
            official.get("de") or official.get("en") or next(iter(official.values()), "—")
        )
        results.append(result)
    return results[:50]


@login_required
@require_http_methods(["GET"])
def dangerous_goods_inspect(request: HttpRequest) -> HttpResponse:
    require_system_admin(request.user)
    context = _dangerous_goods_context()
    query = request.GET.get("q", "").strip()
    context |= {
        "query": query,
        "results": _dg_matches(context["dangerous_goods_document"], query) if query else [],
    }
    return render(request, "ingestion/_dangerous_goods_inspect_modal.html", context)


def _imports_url(*, department: Department, domain: str) -> str:
    """Return the canonical, domain-scoped import landing page.

    A preview already records its domain.  Returning through that durable state
    avoids both user-controlled continuation URLs and the historical hydrants
    fallback after a successful document import.
    """
    names: dict[str, str] = {
        ImportBatch.Domain.HYDRANTS: "ingestion-import-hydrants",
        ImportBatch.Domain.PERSONNEL: "ingestion-import-personnel",
        ImportBatch.Domain.FIRE_PLANS: "ingestion-import-fire-plans",
        ImportBatch.Domain.KLGV_PLANS: "ingestion-import-klgv-plans",
        ImportBatch.Domain.STATION_VEHICLES: "ingestion-import-station-vehicles",
        ImportBatch.Domain.PHONEBOOK: "ingestion-import-phonebook",
    }
    return reverse(names[domain], args=(department.id,))


def _domain_import(request: HttpRequest, department_id, domain: str) -> HttpResponse:
    """Domain routes remain thin adapters over the single authoritative wizard."""
    get_data = request.GET.copy()
    get_data["domain"] = domain
    request.GET = get_data  # type: ignore[assignment]  # Django accepts mutable QueryDict.
    if request.method == "POST":
        post_data = request.POST.copy()
        post_data["domain"] = domain
        request.POST = post_data  # type: ignore[assignment]  # Django accepts mutable QueryDict.
    return imports(request, department_id)


@login_required
@require_http_methods(["GET", "POST"])
def import_hydrants(request: HttpRequest, department_id) -> HttpResponse:
    return _domain_import(request, department_id, ImportBatch.Domain.HYDRANTS)


@login_required
@require_http_methods(["GET", "POST"])
def import_personnel(request: HttpRequest, department_id) -> HttpResponse:
    return _domain_import(request, department_id, ImportBatch.Domain.PERSONNEL)


@login_required
@require_http_methods(["GET", "POST"])
def import_fire_plans(request: HttpRequest, department_id) -> HttpResponse:
    return _domain_import(request, department_id, ImportBatch.Domain.FIRE_PLANS)


@login_required
@require_http_methods(["GET", "POST"])
def import_klgv_plans(request: HttpRequest, department_id) -> HttpResponse:
    return _domain_import(request, department_id, ImportBatch.Domain.KLGV_PLANS)


@login_required
@require_http_methods(["GET", "POST"])
def import_station_vehicles(request: HttpRequest, department_id) -> HttpResponse:
    return _domain_import(request, department_id, ImportBatch.Domain.STATION_VEHICLES)


@login_required
@require_http_methods(["GET", "POST"])
def import_phonebook(request: HttpRequest, department_id) -> HttpResponse:
    return _domain_import(request, department_id, ImportBatch.Domain.PHONEBOOK)


@login_required
@require_http_methods(["GET", "POST"])
def imports(request: HttpRequest, department_id) -> HttpResponse:
    department = _department(request, department_id)
    requested_domain = request.POST.get("domain") or request.GET.get("domain")
    domain_configs: dict[str, dict[str, Any]] = {
        ImportBatch.Domain.HYDRANTS: {
            "formats": (
                (ImportBatch.Format.GEOJSON, "GeoJSON"),
                (ImportBatch.Format.CSV, "CSV"),
            ),
            "mode": ImportBatch.Mode.MERGE,
            "help": (
                "GeoJSON is preferred. CSV is also accepted; coordinates use EPSG:4326 "
                "longitude then latitude."
            ),
            "template": "ingestion/hydrants_import.html",
        },
        ImportBatch.Domain.PERSONNEL: {
            "formats": ((ImportBatch.Format.CSV, "CSV"),),
            "mode": ImportBatch.Mode.UPSERT,
            "help": (
                "Use an active Home Station Short Code or full Station name. "
                "Official email and complete names identify proposed updates. "
                "Review uncertain matches before applying."
            ),
            "template": "ingestion/personnel_import.html",
        },
        ImportBatch.Domain.FIRE_PLANS: {
            "formats": ((ImportBatch.Format.ZIP, "ZIP package"),),
            "mode": ImportBatch.Mode.UPSERT,
            "help": (
                "ZIP packages use fire-plans-manifest-v1.csv. An upsert creates a plan when "
                "its External ID/address identity is new, otherwise it updates that plan."
            ),
            "template": "ingestion/fire_plans_import.html",
        },
        ImportBatch.Domain.KLGV_PLANS: {
            "formats": ((ImportBatch.Format.ZIP, "ZIP package"),),
            "mode": ImportBatch.Mode.UPSERT,
            "help": (
                "ZIP packages use manifest.csv. Object name, address, postal code, and city "
                "are required; coordinates are optional staged review data."
            ),
            "template": "ingestion/klgv_plans_import.html",
        },
        ImportBatch.Domain.STATION_VEHICLES: {
            "formats": ((ImportBatch.Format.CSV, "CSV"),),
            "mode": ImportBatch.Mode.UPSERT,
            "help": (
                "Use station and vehicle rows in one CSV. Vehicle Station references resolve by "
                "Short Code first, then full Station name; unresolved references are reviewed "
                "before final Apply. Omitting a Vehicle never retires it."
            ),
            "template": "ingestion/station_vehicles_import.html",
        },
        ImportBatch.Domain.PHONEBOOK: {
            "formats": ((ImportBatch.Format.CSV, "CSV"),),
            "mode": ImportBatch.Mode.UPSERT,
            "help": (
                "Stage contacts for duplicate review. Personal contacts can include an "
                "official email address. Scope accepts 'department' or an active Station."
            ),
            "template": "ingestion/phonebook_import.html",
        },
    }
    target_domain = requested_domain if requested_domain in domain_configs else None
    initial = {
        key: request.GET[key]
        for key in ("domain", "import_format", "import_mode")
        if key in request.GET
    }
    form = ImportUploadForm(request.POST or None, request.FILES or None, initial=initial)
    if target_domain:
        config = domain_configs[target_domain]
        cast(ChoiceField, form.fields["domain"]).choices = (
            (target_domain, ImportBatch.Domain(target_domain).label),
        )
        cast(ChoiceField, form.fields["import_format"]).choices = config["formats"]
        cast(ChoiceField, form.fields["import_mode"]).choices = (
            (config["mode"], ImportBatch.Mode(config["mode"]).label),
        )
        form.fields["import_format"].initial = config["formats"][0][0]
        form.fields["import_mode"].initial = config["mode"]
    # Django's runtime form field classes are not PEP 585 generics.  Keep the
    # precise type for static checking without evaluating a subscription.
    station_field = cast("ModelChoiceField[Station]", form.fields["station"])
    station_field.queryset = Station.objects.filter(department=department, active=True)
    if request.method == "POST" and form.is_valid():
        source = form.cleaned_data["source"]
        try:
            batch = create_preview(
                actor=request.user,
                department=department,
                domain=form.cleaned_data["domain"],
                import_format=form.cleaned_data["import_format"],
                import_mode=form.cleaned_data["import_mode"],
                filename=source.name,
                payload=source.read(),
                station=form.cleaned_data["station"],
            )
        except ImportError as error:
            form.add_error("source", str(error))
        else:
            return redirect("ingestion-preview", department_id=department.id, batch_id=batch.id)
    template_name = (
        domain_configs[target_domain].get("template", "ingestion/imports.html")
        if target_domain
        else "ingestion/imports.html"
    )
    return render(
        request,
        template_name,
        {
            "department": department,
            "form": form,
            "batches": ImportBatch.objects.filter(
                department=department, **({"domain": target_domain} if target_domain else {})
            ).order_by("-created_at", "-id")[:20],
            "target_domain": target_domain,
            "domain_help": domain_configs[target_domain]["help"] if target_domain else None,
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def preview(request: HttpRequest, department_id, batch_id) -> HttpResponse:
    department = _department(request, department_id)
    batch = get_object_or_404(ImportBatch, pk=batch_id, department=department)
    if request.method == "POST":
        try:
            applied = apply_preview(actor=request.user, batch_id=batch.id)
        except (ImportError, ImportValidationError) as error:
            messages.error(request, str(error))
            batch.refresh_from_db()
        else:
            rejected = len(applied.validation_summary.get("document_failures", []))
            if rejected:
                messages.warning(
                    request,
                    f"Import applied with {rejected} rejected document(s); "
                    "publication is scheduled separately.",
                )
            else:
                messages.success(request, "Import applied; publication is scheduled separately.")
            return redirect(_imports_url(department=department, domain=batch.domain))
    context: dict[str, Any] = {"batch": batch}
    if batch.status == ImportBatch.Status.PREVIEW_READY:
        review = (
            phonebook_review_context(batch)
            if batch.domain == ImportBatch.Domain.PHONEBOOK
            else _review_context(request, batch)
        )
        if review is not None:
            context.update(_review_region_context(batch, review=review))
    return _render_preview_page(request, department, **context)


def _render_preview_page(
    request: HttpRequest, department: Department, *, batch: ImportBatch, **context
) -> HttpResponse:
    if batch.domain in {ImportBatch.Domain.PERSONNEL, ImportBatch.Domain.PHONEBOOK}:
        context["privacy_enabled"] = portal_is_enabled(department)
    if (
        batch.domain == ImportBatch.Domain.PERSONNEL
        and batch.status == ImportBatch.Status.PREVIEW_READY
    ):
        context["personnel_page"] = Paginator(list(personnel_preview_rows(batch)), 50).get_page(
            request.GET.get("page")
        )
    if (
        batch.domain == ImportBatch.Domain.PHONEBOOK
        and batch.status == ImportBatch.Status.PREVIEW_READY
    ):
        context["phonebook_page"] = Paginator(batch.normalized_intent.get("rows", []), 50).get_page(
            request.GET.get("page")
        )
    return render(
        request,
        "ingestion/phonebook_preview.html"
        if batch.domain == ImportBatch.Domain.PHONEBOOK
        else "ingestion/preview.html",
        {
            "department": department,
            "batch": batch,
            "import_url": _imports_url(department=department, domain=batch.domain),
            **context,
        },
    )


def _review_context(request: HttpRequest, batch: ImportBatch) -> dict[str, Any] | None:
    if batch.domain not in {
        ImportBatch.Domain.FIRE_PLANS,
        ImportBatch.Domain.KLGV_PLANS,
        ImportBatch.Domain.STATION_VEHICLES,
        ImportBatch.Domain.PERSONNEL,
        ImportBatch.Domain.PHONEBOOK,
    }:
        return None
    requested_index = request.GET.get("review")
    try:
        index = int(requested_index) if requested_index is not None else None
    except (TypeError, ValueError):
        index = None
    return review_context(batch, index)


def _review_region_context(
    batch: ImportBatch,
    *,
    review: dict[str, Any] | None = None,
    coordinate_data=None,
    coordinate_row_index: int | None = None,
) -> dict[str, Any]:
    """Prepare the shared review fragment, including any staged coordinate form."""
    review = review or review_context(batch)
    # Coordinate review is a capability of spatial/document imports, not a
    # universal wizard requirement. Phonebook reconciliation has no such data.
    coordinate_items = review.get("coordinate_items", [])
    current_key = review["current"].get("key") if review["current"] else None
    coordinate_item = next(
        (
            item
            for item in coordinate_items
            if coordinate_row_index is not None and item["index"] == coordinate_row_index
        ),
        None,
    )
    if coordinate_item is None and current_key is not None:
        coordinate_item = next(
            (item for item in coordinate_items if item.get("review_key") == current_key), None
        )
    if coordinate_item is None and not review["current"]:
        coordinate_item = next(iter(coordinate_items), None)
    coordinate_form = None
    if coordinate_item is not None:
        coordinate_form = FirePlanCoordinateReviewForm(
            coordinate_data,
            longitude=coordinate_item["longitude"],
            latitude=coordinate_item["latitude"],
        )
    station_resolution_form = None
    personnel_resolution_form = None
    current = review.get("current")
    if batch.domain == ImportBatch.Domain.STATION_VEHICLES and isinstance(current, dict):
        kind = str(current.get("kind", ""))
        if kind in {"missing", "ambiguous"}:
            initial = {
                "short_code": "",
                "name": "",
            }
            source = next(
                (
                    row
                    for row in batch.normalized_intent.get("rows", [])
                    if isinstance(row, dict) and row.get("key") == current.get("key")
                ),
                {},
            )
            if isinstance(source, dict):
                initial.update(
                    {
                        "short_code": source.get("station_short_code", ""),
                        "name": source.get("station_name", ""),
                        "street": source.get("street", ""),
                        "house_number": source.get("house_number", ""),
                        "postal_code": source.get("postal_code", ""),
                        "city": source.get("city", ""),
                    }
                )
            station_resolution_form = StationVehicleResolutionForm(
                coordinate_data,
                department=batch.department,
                resolution_kind=kind,
                candidate_ids=current.get("candidate_ids", []),
                initial=initial,
            )
    if batch.domain == ImportBatch.Domain.PERSONNEL and isinstance(current, dict):
        if current.get("kind") == "personnel_ambiguous_home_station":
            personnel_resolution_form = StationVehicleResolutionForm(
                coordinate_data,
                department=batch.department,
                resolution_kind="ambiguous",
                candidate_ids=current.get("candidate_ids", []),
            )
    return {
        "batch": batch,
        "review": review,
        "coordinate_item": coordinate_item,
        "coordinate_form": coordinate_form,
        "station_resolution_form": station_resolution_form,
        "personnel_resolution_form": personnel_resolution_form,
    }


def _render_review_region(
    request: HttpRequest,
    department: Department,
    batch: ImportBatch,
    *,
    review_error: str = "",
    **kwargs,
) -> HttpResponse:
    return render(
        request,
        "ingestion/partials/_review_region.html",
        {
            "department": department,
            "review_error": review_error,
            **_review_region_context(batch, **kwargs),
        },
    )


def _review_decide(request, department_id, batch_id, key, decision) -> HttpResponse:
    department = _department(request, department_id)
    batch = get_object_or_404(ImportBatch, pk=batch_id, department=department)
    try:
        review = review_context(batch)
        coordinate_item = next(
            (item for item in review["coordinate_items"] if item.get("review_key") == key),
            None,
        )
        coordinate_form = None
        if decision == "approved" and coordinate_item is not None:
            coordinate_form = FirePlanCoordinateReviewForm(
                request.POST,
                longitude=coordinate_item["longitude"],
                latitude=coordinate_item["latitude"],
            )
            if not coordinate_form.is_valid():
                context = _review_region_context(
                    batch,
                    review=review,
                    coordinate_data=request.POST,
                    coordinate_row_index=coordinate_item["index"],
                )
                if request.headers.get("HX-Request") == "true":
                    return render(
                        request,
                        "ingestion/partials/_review_region.html",
                        {"department": department, **context},
                    )
                return _render_preview_page(request, department, **context)
        with transaction.atomic():
            if coordinate_form is not None:
                batch = set_review_coordinates(
                    actor=request.user,
                    batch_id=batch.id,
                    row_index=cast(dict[str, Any], coordinate_item)["index"],
                    longitude=coordinate_form.cleaned_data["longitude"],
                    latitude=coordinate_form.cleaned_data["latitude"],
                )
            batch = set_review_decision(
                actor=request.user,
                batch_id=batch.id,
                key=key,
                decision=decision,
                personnel_identity=request.POST.get("personnel_identity", ""),
            )
    except ImportError as error:
        if request.headers.get("HX-Request") == "true":
            batch.refresh_from_db()
            return _render_review_region(request, department, batch, review_error=str(error))
        messages.error(request, str(error))
    if request.headers.get("HX-Request") == "true":
        batch.refresh_from_db()
        return _render_review_region(request, department, batch)
    # Re-enter the wizard without a positional index so ``review_context``
    # selects the next unresolved update deterministically.
    return redirect("ingestion-preview", department_id=department.id, batch_id=batch.id)


@login_required
@require_http_methods(["POST"])
def review_approve(request: HttpRequest, department_id, batch_id, key) -> HttpResponse:
    return _review_decide(request, department_id, batch_id, key, "approved")


@login_required
@require_http_methods(["POST"])
def review_skip(request: HttpRequest, department_id, batch_id, key) -> HttpResponse:
    return _review_decide(request, department_id, batch_id, key, "skipped")


@login_required
@require_http_methods(["POST"])
def review_phonebook(request: HttpRequest, department_id, batch_id, row_index: int) -> HttpResponse:
    department = _department(request, department_id)
    batch = get_object_or_404(ImportBatch, pk=batch_id, department=department)
    try:
        set_phonebook_reconciliation(
            actor=request.user,
            batch_id=batch.id,
            row_index=row_index,
            action=request.POST.get("action", ""),
        )
    except ImportError as error:
        messages.error(request, str(error))
    return redirect("ingestion-preview", department_id=department.id, batch_id=batch.id)


@login_required
@require_http_methods(["POST"])
def review_station_resolution(request: HttpRequest, department_id, batch_id, key) -> HttpResponse:
    department = _department(request, department_id)
    batch = get_object_or_404(ImportBatch, pk=batch_id, department=department)
    review = review_context(batch)
    current = review.get("current")
    kind = str(current.get("kind", "")) if isinstance(current, dict) else ""
    if kind not in {"missing", "ambiguous"} or str(cast(dict[str, Any], current).get("key")) != key:
        messages.error(request, "Station review target is unavailable.")
        return redirect("ingestion-preview", department_id=department.id, batch_id=batch.id)
    context = _review_region_context(batch, review=review, coordinate_data=request.POST)
    form = context["station_resolution_form"]
    if form is None or not form.is_valid():
        if request.headers.get("HX-Request") == "true":
            return render(
                request,
                "ingestion/partials/_review_region.html",
                {"department": department, **context},
            )
        return _render_preview_page(request, department, **context)
    try:
        set_station_vehicle_resolution(
            actor=request.user,
            batch_id=batch.id,
            key=key,
            resolution_kind=kind,
            values=form.cleaned_data,
        )
    except ImportError as error:
        messages.error(request, str(error))
    batch.refresh_from_db()
    if request.headers.get("HX-Request") == "true":
        return _render_review_region(request, department, batch)
    return redirect("ingestion-preview", department_id=department.id, batch_id=batch.id)


@login_required
@require_http_methods(["POST"])
def review_personnel_home_station_resolution(
    request: HttpRequest, department_id, batch_id, key
) -> HttpResponse:
    department = _department(request, department_id)
    batch = get_object_or_404(ImportBatch, pk=batch_id, department=department)
    review = review_context(batch)
    current = review.get("current")
    if (
        not isinstance(current, dict)
        or current.get("kind") != "personnel_ambiguous_home_station"
        or str(current.get("key")) != key
    ):
        messages.error(request, "Home Station review target is unavailable.")
        return redirect("ingestion-preview", department_id=department.id, batch_id=batch.id)
    context = _review_region_context(batch, review=review, coordinate_data=request.POST)
    form = context["personnel_resolution_form"]
    if form is None or not form.is_valid():
        if request.headers.get("HX-Request") == "true":
            return render(
                request,
                "ingestion/partials/_review_region.html",
                {"department": department, **context},
            )
        return _render_preview_page(request, department, **context)
    try:
        set_personnel_home_station_resolution(
            actor=request.user,
            batch_id=batch.id,
            key=key,
            station=form.cleaned_data["station_id"],
        )
    except ImportError as error:
        messages.error(request, str(error))
    batch.refresh_from_db()
    if request.headers.get("HX-Request") == "true":
        return _render_review_region(request, department, batch)
    return redirect("ingestion-preview", department_id=department.id, batch_id=batch.id)


@login_required
@require_http_methods(["POST"])
def review_coordinates(
    request: HttpRequest, department_id, batch_id, row_index: int
) -> HttpResponse:
    department = _department(request, department_id)
    batch = get_object_or_404(ImportBatch, pk=batch_id, department=department)
    context = _review_region_context(
        batch, coordinate_data=request.POST, coordinate_row_index=row_index
    )
    coordinate_item = context["coordinate_item"]
    if coordinate_item is None:
        messages.error(request, "Coordinate review target is unavailable.")
        return redirect("ingestion-preview", department_id=department.id, batch_id=batch.id)
    coordinate_form = context["coordinate_form"]
    if not coordinate_form.is_valid():
        if request.headers.get("HX-Request") == "true":
            return render(
                request,
                "ingestion/partials/_review_region.html",
                {"department": department, **context},
            )
        return _render_preview_page(request, department, **context)
    try:
        set_review_coordinates(
            actor=request.user,
            batch_id=batch.id,
            row_index=row_index,
            longitude=coordinate_form.cleaned_data["longitude"],
            latitude=coordinate_form.cleaned_data["latitude"],
        )
    except ImportError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, "Coordinates added to the staged Fire Plan preview.")
    batch.refresh_from_db()
    if request.headers.get("HX-Request") == "true":
        return _render_review_region(request, department, batch)
    return redirect("ingestion-preview", department_id=department.id, batch_id=batch.id)


@login_required
@require_http_methods(["POST"])
def review_approve_all(request: HttpRequest, department_id, batch_id) -> HttpResponse:
    department = _department(request, department_id)
    batch = get_object_or_404(ImportBatch, pk=batch_id, department=department)
    if request.POST.get("confirm") != "true":
        messages.error(request, "Approve-all requires explicit confirmation.")
        return redirect("ingestion-preview", department_id=department.id, batch_id=batch.id)
    try:
        approve_all_review_decisions(actor=request.user, batch_id=batch.id)
    except ImportError as error:
        messages.error(request, str(error))
    return redirect("ingestion-preview", department_id=department.id, batch_id=batch.id)


@login_required
@require_http_methods(["POST"])
def cancel(request: HttpRequest, department_id, batch_id) -> HttpResponse:
    department = _department(request, department_id)
    batch = get_object_or_404(ImportBatch, pk=batch_id, department=department)
    try:
        cancel_preview(actor=request.user, batch_id=batch.id)
    except ImportError as error:
        messages.error(request, str(error))
        return redirect("ingestion-preview", department_id=department.id, batch_id=batch.id)
    messages.success(request, "Import preview cancelled; no canonical data changed.")
    return redirect(_imports_url(department=department, domain=batch.domain))
