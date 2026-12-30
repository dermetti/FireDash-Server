# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

import hashlib
from collections.abc import Iterator, Set
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pikepdf


class PdfValidationError(ValueError):
    """A PDF was rejected for a content/safety reason.

    ``code`` is a stable machine-readable reason code; ``message`` is a concise
    human-readable explanation.
    """

    def __init__(self, message: str, *, code: str = "invalid_pdf") -> None:
        super().__init__(message)
        self.code = code
        self.category = ""


PROHIBITED_NAMES = {
    "/JS",
    "/JavaScript",
    "/Launch",
    "/SubmitForm",
    "/ImportData",
    "/EmbeddedFiles",
    "/EmbeddedFile",
    "/EF",
    "/AF",
    "/Collection",
    "/RichMedia",
    "/Movie",
    "/Sound",
    "/XFA",
    "/GoToR",
    "/URI",
}


def validate_pdf(
    path: Path,
    *,
    original_filename: str | None = None,
    strict: bool = False,
    max_input_bytes: int | None = None,
    max_output_bytes: int | None = None,
    max_pages: int | None = None,
) -> tuple[int, int, str]:
    # Explicit limits let the root-owned worker reuse this policy without Django
    # or any application settings/environment. Native parsing is worker-only.
    if max_input_bytes is None or max_output_bytes is None or max_pages is None:
        from django.conf import settings

        max_input_bytes = settings.MAX_PDF_INPUT_BYTES
        max_output_bytes = settings.MAX_PDF_OUTPUT_BYTES
        max_pages = settings.MAX_PDF_PAGES
    _validate_pdf_file(
        path,
        original_filename=original_filename,
        max_input_bytes=max_input_bytes,
        max_output_bytes=max_output_bytes,
    )
    return _inspect_pdf(path, strict=strict, max_pages=max_pages)


def _validate_pdf_file(
    path: Path,
    *,
    original_filename: str | None,
    max_input_bytes: int,
    max_output_bytes: int,
) -> None:
    if original_filename is not None and not original_filename.casefold().endswith(".pdf"):
        raise PdfValidationError("Only PDF uploads are accepted.", code="unsupported_extension")
    if path.stat().st_size > max_input_bytes and original_filename is not None:
        raise PdfValidationError(
            "PDF input exceeds the configured size limit.", code="input_too_large"
        )
    if path.stat().st_size > max_output_bytes and original_filename is None:
        raise PdfValidationError(
            "Sanitized PDF exceeds the configured size limit.", code="output_too_large"
        )
    with path.open("rb") as stream:
        signature = stream.read(5)
    if signature != b"%PDF-":
        raise PdfValidationError(
            "Upload does not have a PDF signature.", code="invalid_pdf_signature"
        )
    _validate_mime(path)


def _validate_mime(path: Path) -> None:
    try:
        import magic
    except ImportError as error:
        raise RuntimeError("PDF MIME dependency is unavailable.") from error
    try:
        mime_type = magic.from_file(str(path), mime=True)
    except Exception as error:
        raise RuntimeError("PDF MIME inspection failed.") from error
    if mime_type != "application/pdf":
        raise PdfValidationError(
            "Upload MIME type is not application/pdf.", code="invalid_pdf_mime"
        )


def _has_syntax_problems(document: object) -> bool:
    # Debian 13's pikepdf 9.5 uses check(); 9.10 introduced the replacement,
    # and pikepdf 10 removed check(). Never retry a failed modern checker.
    checker = getattr(document, "check_pdf_syntax", None)
    if checker is None:
        checker = getattr(document, "check", None)
    if not callable(checker):
        raise RuntimeError("PDF syntax-checking API is unavailable.")
    try:
        problems = checker()
    except Exception as error:
        # In particular, do not let the outer PdfError handler classify an
        # unexpected checker failure as a positively identified content issue.
        raise RuntimeError("PDF syntax inspection failed.") from error
    if not isinstance(problems, list) or any(not isinstance(item, str) for item in problems):
        raise RuntimeError("PDF syntax checker returned an unsupported result.")
    return bool(problems)


@contextmanager
def _validated_document(
    path: Path, *, strict: bool, max_pages: int
) -> Iterator[tuple["pikepdf.Pdf", int]]:
    import pikepdf

    try:
        with pikepdf.open(path, attempt_recovery=not strict) as document:
            if document.is_encrypted:
                raise PdfValidationError("Encrypted PDFs are not accepted.", code="encrypted_pdf")
            page_count = len(document.pages)
            if strict and (page_count == 0 or _has_syntax_problems(document)):
                raise PdfValidationError(
                    "PDF is empty or structurally invalid.", code="malformed_pdf"
                )
            if page_count > max_pages:
                raise PdfValidationError("PDF page limit exceeded.", code="page_limit_exceeded")
            yield document, page_count
    except pikepdf.PasswordError:
        raise PdfValidationError("Encrypted PDFs are not accepted.", code="encrypted_pdf") from None
    except PdfValidationError:
        raise
    except pikepdf.PdfError as error:
        raise PdfValidationError(
            "PDF is malformed or cannot be parsed.", code="malformed_pdf"
        ) from error


def _inspect_pdf(path: Path, *, strict: bool = False, max_pages: int) -> tuple[int, int, str]:
    with _validated_document(path, strict=strict, max_pages=max_pages) as (document, page_count):
        _validate_content(document.Root)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return path.stat().st_size, page_count, digest


def _validate_content(value: object, *, prohibited_names: Set[str] = PROHIBITED_NAMES) -> None:
    name = _first_prohibited_name(value, prohibited_names=prohibited_names)
    if name:
        error = PdfValidationError(
            "PDF contains prohibited active or external content.", code="prohibited_pdf_content"
        )
        error.category = _CATEGORIES.get(name, "")
        raise error


_CATEGORIES = {
    "/EmbeddedFiles": "attachments",
    "/EmbeddedFile": "attachments",
    "/EF": "attachments",
    "/AF": "attachments",
    "/JS": "scripts",
    "/JavaScript": "scripts",
    "/Launch": "scripts",
    "/SubmitForm": "actions",
    "/ImportData": "actions",
    "/GoToR": "actions",
    "/URI": "actions",
    "/XFA": "forms",
    "/RichMedia": "media",
    "/Movie": "media",
    "/Sound": "media",
}


def _is_font_alias(item: object) -> bool:
    """Only a font binding can use /URI as a local page font identifier."""
    import pikepdf

    return (
        isinstance(item, pikepdf.Dictionary)
        and item.get("/Type") == pikepdf.Name.Font
        and item.get("/Subtype") in (pikepdf.Name.Type1, pikepdf.Name.TrueType, pikepdf.Name.Type0)
        and isinstance(item.get("/BaseFont"), pikepdf.Name)
        and len(str(item["/BaseFont"])) > 1
    )


def _page_tree_ids(root: object) -> set[tuple[int, int]]:
    """Only real page-tree nodes can introduce a trusted resource context."""
    import pikepdf

    ids: set[tuple[int, int]] = set()
    if not isinstance(root, pikepdf.Dictionary):
        return ids
    pending = [root.get("/Pages")]
    arrays: set[tuple[int, int]] = set()
    while pending:
        node = pending.pop()
        if not isinstance(node, pikepdf.Dictionary) or not node.is_indirect or node.objgen in ids:
            continue
        kind = node.get("/Type")
        if kind not in (pikepdf.Name.Pages, pikepdf.Name.Page):
            continue
        ids.add(node.objgen)
        kids = node.get("/Kids")
        if kind == pikepdf.Name.Pages and isinstance(kids, pikepdf.Array):
            if kids.is_indirect:
                if kids.objgen in arrays:
                    continue
                arrays.add(kids.objgen)
            pending.extend(kids[i] for i in range(len(kids)))
    return ids


def _first_prohibited_name(
    value: object,
    seen: set[tuple[tuple[int, int], str]] | None = None,
    *,
    prohibited_names: Set[str] = PROHIBITED_NAMES,
    context: str = "",
    page_ids: set[tuple[int, int]] | None = None,
) -> str | None:
    if page_ids is None:
        page_ids = _page_tree_ids(value) if "/URI" in prohibited_names else set()
    if seen is None:
        seen = set()
    objgen = getattr(value, "objgen", None)
    if objgen and objgen != (0, 0):
        # A shared font map seen elsewhere must also pass the ordinary policy.
        if (objgen, context) in seen:
            return None
        seen.add((objgen, context))
    import pikepdf

    if isinstance(value, pikepdf.Name):
        return str(value) if str(value) in prohibited_names else None
    if isinstance(value, pikepdf.Dictionary | pikepdf.Stream):
        for key, item in value.items():
            if str(key) in prohibited_names and not (
                context == "fonts" and key == "/URI" and _is_font_alias(item)
            ):
                return str(key)
            child_context = ""
            if isinstance(item, pikepdf.Dictionary):
                if key == "/Resources" and objgen in page_ids:
                    child_context = "resources"
                elif context == "resources" and key == "/Font":
                    child_context = "fonts"
            if name := _first_prohibited_name(
                item,
                seen,
                prohibited_names=prohibited_names,
                context=child_context,
                page_ids=page_ids,
            ):
                return name
    elif isinstance(value, pikepdf.Array):
        for index in range(len(value)):
            if name := _first_prohibited_name(
                value[index], seen, prohibited_names=prohibited_names, page_ids=page_ids
            ):
                return name
    # PDF strings are ordinary document text, never PDF names.
    return None
