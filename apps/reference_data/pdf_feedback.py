# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from django.conf import settings

_FAILURE = (
    "Die PDF-Verarbeitung ist derzeit nicht verfügbar. Bitte versuchen "
    "Sie es später erneut "
    "oder wenden Sie sich an die Systemadministration."
)
_MESSAGES = {
    "unsupported_extension": (
        "Die Dateiendung ist ungültig. Bitte exportieren Sie das Dokument als"
        " Datei mit der Endung .pdf."
    ),
    "invalid_pdf_signature": "Die PDF-Kennung fehlt. Bitte exportieren Sie die Datei als PDF.",
    "invalid_pdf_mime": (
        "Der Dateityp wurde nicht als PDF erkannt. Bitte exportieren Sie das "
        "Original erneut als PDF."
    ),
    "encrypted_pdf": (
        "Die PDF ist passwortgeschützt. Bitte entfernen Sie den "
        "Passwortschutz und laden Sie die Datei erneut hoch."
    ),
    "malformed_pdf": (
        "Die PDF konnte nicht vollständig gelesen werden. Bitte exportieren "
        "Sie das Dokument erneut als PDF."
    ),
    "sanitizer_timeout": (
        "Die PDF-Verarbeitung hat das Zeitlimit überschritten. Bitte "
        "versuchen Sie es erneut oder wenden Sie sich an die "
        "Systemadministration."
    ),
    "sanitizer_failure": _FAILURE,
}
_PROHIBITED = {
    "attachments": (
        "Die PDF enthält eingebettete oder verknüpfte Dateien. Bitte "
        "entfernen Sie die Dateianhänge und laden Sie diese bei Bedarf "
        "separat hoch."
    ),
    "scripts": (
        "Die PDF enthält Skripte oder ausführbare Aktionen. Bitte exportieren"
        " Sie eine statische PDF ohne diese Aktionen."
    ),
    "actions": (
        "Die PDF enthält nicht unterstützte interaktive oder externe "
        "Aktionen. Bitte exportieren Sie eine statische PDF ohne diese "
        "Aktionen."
    ),
    "forms": (
        "Die PDF enthält ein dynamisches Formular. Bitte exportieren Sie eine"
        " statische PDF ohne dynamische Formularfelder."
    ),
    "media": (
        "Die PDF enthält Multimedia-Inhalte. Bitte entfernen Sie diese und "
        "exportieren Sie das Dokument erneut als PDF."
    ),
}


def _size(limit: int) -> str:
    if limit and limit % (1024**2) == 0:
        return f"{limit // (1024**2)} MiB"
    return f"{limit} Byte"


def pdf_message(
    code: str, category: str = "", *, library: bool = False, quota: int | None = None
) -> str:
    """Only trusted, bounded reasons and effective server limits reach the UI."""
    if code in {"prohibited_pdf_content", "sanitizer_content_rejected"}:
        return _PROHIBITED.get(
            category,
            (
                "Die PDF enthält aktive Inhalte, die nicht sicher entfernt werden "
                "konnten. Bitte exportieren Sie eine statische PDF ohne interaktive "
                "Aktionen."
            ),
        )
    if code in {"package_too_large", "expanded_package_too_large"}:
        expanded = code == "expanded_package_too_large"
        limit = (
            settings.MAX_PDF_PACKAGE_EXPANDED_BYTES
            if expanded
            else settings.MAX_INGEST_UPLOAD_BYTES
        )
        label = "Das entpackte PDF-Paket" if expanded else "Das PDF-Paket"
        return (
            f"{label} überschreitet das Limit von {_size(limit)}. Bitte teilen Sie das Paket auf."
        )
    if code == "page_limit_exceeded":
        return (
            "Die PDF hat zu viele Seiten. Bitte teilen Sie das Dokument in "
            f"Dateien mit höchstens {settings.MAX_PDF_PAGES} Seiten auf."
        )
    if code == "quota_exceeded" and quota is not None:
        return (
            f"Der Speicherplatz der Bibliothek (Limit {_size(quota)}) reicht nicht"
            " aus. Bitte schaffen Sie Platz oder lassen Sie das Limit erhöhen."
        )
    if code in {"input_too_large", "output_too_large"}:
        original = code == "input_too_large"
        limit = settings.MAX_PDF_INPUT_BYTES if original else settings.MAX_PDF_OUTPUT_BYTES
        if library:
            limit = min(limit, settings.FILE_LIBRARY_MAX_FILE_BYTES)
        label = "Die Originaldatei" if original else "Die verarbeitete PDF"
        return (
            f"{label} überschreitet das Limit von {_size(limit)}. Bitte "
            "verkleinern oder teilen Sie das Dokument."
        )
    return _MESSAGES.get(code, _FAILURE)


def pdf_error_message(error: BaseException, *, library: bool = False) -> str:
    return pdf_message(
        getattr(error, "code", "sanitizer_failure"), getattr(error, "category", ""), library=library
    )


def upload_message(filename: str, links_removed: bool, *, replaced: bool) -> str:
    action = "ersetzt" if replaced else "hochgeladen"
    message = f"{filename}: Dokument erfolgreich {action}."
    if links_removed:
        message += (
            " Externe Verknüpfungen wurden aus Sicherheitsgründen deaktiviert. "
            "Sichtbare Kontaktdaten bleiben erhalten."
        )
    return message
