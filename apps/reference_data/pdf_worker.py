# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Standalone worker; installed with pdf_validation.py, never the application.

Executed by systemd as fire_pdf_sanitizer using Debian's isolated interpreter.
Only the two fixed job mounts are available. No command-line paths are accepted.
"""

import json
import os
import re

# Only the fixed qpdf executable is invoked with job-local paths, without a shell.
import subprocess  # nosec B404
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import BinaryIO, cast
from urllib.parse import urlsplit

import pikepdf

# Python -I excludes the script directory. This directory and both installed
# files are root-owned and not writable by either application or sanitizer.
if __package__:
    from .pdf_validation import (
        PROHIBITED_NAMES,
        PdfValidationError,
        _first_prohibited_name,
        _validate_content,
        _validate_pdf_file,
        _validated_document,
        validate_pdf,
    )
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from pdf_validation import (  # type: ignore[import-not-found,no-redef]
        PROHIBITED_NAMES,
        PdfValidationError,
        _first_prohibited_name,
        _validate_content,
        _validate_pdf_file,
        _validated_document,
        validate_pdf,
    )

INPUT = Path("/run/fire-pdf-sanitizer/input.pdf")
OUTPUT = Path("/run/fire-pdf-sanitizer/output/sanitized.pdf")
QPDF = "/usr/bin/qpdf"


def _is_ordinary_uri_link(annotation: pikepdf.Object) -> bool:
    if (
        not isinstance(annotation, pikepdf.Dictionary)
        or annotation.get("/Subtype") != pikepdf.Name.Link
        or annotation.get("/Type", pikepdf.Name.Annot) != pikepdf.Name.Annot
        or "/Dest" in annotation
        or "/AA" in annotation
    ):
        return False
    action = annotation.get("/A")
    if (
        not isinstance(action, pikepdf.Dictionary)
        or action.get("/S") != pikepdf.Name.URI
        # A chain or unknown entry makes the action ineligible for removal.
        or set(action.keys()) - {"/S", "/URI", "/Type", "/IsMap"}
        or action.get("/Type", pikepdf.Name.Action) != pikepdf.Name.Action
        or ("/IsMap" in action and action["/IsMap"] is not False)
    ):
        return False
    uri = action.get("/URI")
    if not isinstance(uri, pikepdf.String):
        return False
    try:
        target = bytes(uri).decode("ascii")
        # urlsplit is purely syntactic. Never resolve a host or fetch a target.
        if re.search(
            r"[^a-zA-Z0-9._~:/?#\[\]@!$&'()*+,;=%-]|%(?![0-9a-fA-F]{2})|%(?:[01][0-9a-fA-F]|7[fF])",
            target,
        ):
            return False
        parsed = urlsplit(target)
        if parsed.scheme in {"mailto", "tel", "sms", "fax", "geo"}:
            # Opaque contact addresses have no authority. Classify their shape
            # only, without interpreting parameters or resolving destinations.
            if parsed.netloc or not parsed.path or "/" in parsed.path or parsed.fragment:
                return False
            if parsed.scheme == "mailto":
                return bool(
                    re.fullmatch(
                        r"[^@,:]+@[^@,:]+(?:,[^@,:]+@[^@,:]+)*", parsed.path.replace("%40", "@")
                    )
                )
            address = parsed.path.partition(";")[0]
            if parsed.scheme == "geo":
                return bool(re.fullmatch(r"-?\d+(?:\.\d+)?(?:,-?\d+(?:\.\d+)?){1,2}", address))
            return bool(re.fullmatch(r"(?:\+|%2[Bb])?[0-9().*-]+", address)) and any(
                digit.isdigit() for digit in address
            )
        if parsed.scheme == "file" and not parsed.netloc:
            return (
                parsed.path.startswith("/")
                and not parsed.path.startswith("//")
                and len(parsed.path) > 1
            )
        port = parsed.port
        return (
            # File URI actions are eligible only for removal. Never access their targets.
            parsed.scheme in {"http", "https", "ftp", "ftps", "file"}
            and bool(parsed.hostname)
            and not parsed.netloc.endswith(":")
            and "@" not in parsed.netloc
            and (port is None or port > 0)
        )
    except ValueError:
        return False


def _strip_uri_links(document: pikepdf.Pdf) -> bool:
    removed = False
    for page in document.pages:
        annotations = page.obj.get("/Annots")
        if not isinstance(annotations, pikepdf.Array):
            continue
        retained = [annotations[index] for index in range(len(annotations))]
        changed = False
        for index, annotation in enumerate(retained):
            if not _is_ordinary_uri_link(annotation):
                continue
            # Replace only the page's annotation reference. An action, annotation,
            # or annotation array shared elsewhere still faces the full name policy.
            clean = pikepdf.Dictionary(
                {key: value for key, value in annotation.items() if key != "/A"}
            )
            retained[index] = document.make_indirect(clean) if annotation.is_indirect else clean
            changed = True
        if changed:
            page.obj["/Annots"] = pikepdf.Array(retained)
            removed = True
    return removed


def _prepare_input(
    source: Path,
    rewritten: BinaryIO,
    *,
    strict: bool,
    max_input_bytes: int,
    max_output_bytes: int,
    max_pages: int,
) -> bool:
    _validate_pdf_file(
        source,
        original_filename="input.pdf",
        max_input_bytes=max_input_bytes,
        max_output_bytes=max_output_bytes,
    )
    with _validated_document(source, strict=strict, max_pages=max_pages) as (document, _):
        if not _first_prohibited_name(document.Root):
            return False
        # Inspect the complete original graph, including nested and chained actions,
        # before editing it. Only URI names are eligible for removal.
        _validate_content(document.Root, prohibited_names=PROHIBITED_NAMES - {"/URI"})
        removed = _strip_uri_links(document)
        _validate_content(document.Root)
        try:
            document.save(rewritten, fix_metadata_version=False)
        except pikepdf.PdfError:
            raise RuntimeError("PDF sanitizer could not write the intermediate file.") from None
    rewritten.flush()
    if os.fstat(rewritten.fileno()).st_size > max_output_bytes:
        raise PdfValidationError(
            "Sanitized PDF exceeds the configured size limit.", code="output_too_large"
        )
    return removed


def process(source: Path, output: Path) -> str:
    with (output.parent / "request.json").open("rb") as stream:
        raw = stream.read(257)
    if len(raw) > 256:
        raise ValueError("Invalid worker policy.")
    policy = json.loads(raw)
    if (
        not isinstance(policy, dict)
        or set(policy) != {"strict", "max_input_bytes", "max_output_bytes", "max_pages"}
        or type(policy["strict"]) is not bool
        or any(
            type(policy[key]) is not int or not 0 <= policy[key] <= 2**31 - 1
            for key in ("max_input_bytes", "max_output_bytes", "max_pages")
        )
    ):
        raise ValueError("Invalid worker policy.")
    try:
        # A private direct child can be unlinked by the backend after a hard kill.
        with NamedTemporaryFile(
            dir=output.parent, prefix="links-removed-", suffix=".pdf"
        ) as rewritten:
            needs_rewrite = _prepare_input(source, cast(BinaryIO, rewritten.file), **policy)
            prepared = rewritten.name if needs_rewrite else source
            # Exit 2 is ambiguous; never translate process failure into content rejection.
            subprocess.run(  # nosec B603
                [
                    QPDF,
                    "--deterministic-id",
                    "--object-streams=disable",
                    "--warning-exit-0",
                    str(prepared),
                    str(output),
                ],
                check=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=45,
            )
        size, pages, digest = validate_pdf(output, **(policy | {"strict": True}))
    except PdfValidationError as error:
        return f"ERR content {error.code}" + (f" {error.category}" if error.category else "")
    return f"OK {size} {pages} {digest}" + (" cleaned" if needs_rewrite else "")


def main() -> None:
    if os.geteuid() == 0:
        raise RuntimeError("PDF parsing must never run as root.")
    result = process(INPUT, OUTPUT)
    # A crash, timeout or operational exception never publishes a result.
    with (OUTPUT.parent / "result.txt").open("x", encoding="ascii") as stream:
        stream.write(result + "\n")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit("PDF sanitizer failed.")
