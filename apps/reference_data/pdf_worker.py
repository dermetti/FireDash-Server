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


def _removal_candidate(uri: pikepdf.Object) -> str:
    """Classify only. Never write back, open or log the resulting string."""
    raw = bytes(uri)
    if not raw.isascii() or b" " in raw:
        # Some exporters leave literal spaces or umlauts in HTTP paths.
        # Keep the authority, query, fragment and percent escapes under the
        # original rules. Do not let URL parsing silently discard controls.
        if any(c < 32 or c == 127 for c in raw):
            return ""
        try:
            target = raw.decode("utf-8")
        except UnicodeDecodeError:
            target = str(uri)  # PDFDocEncoding
        match = re.fullmatch(r"(https?://[^/?#]+)(/[^?#]*)([?#].*)?", target, re.I)
        if not match:
            return ""
        host, path, tail = match.groups("")
        return host + re.sub(r"[ ÄÖÜäöüß]", "_", path) + tail

    target = raw.decode("ascii")
    if target[:7].lower() == "mailto:" and "?" in target and "%0" in target:
        # RFC 6068 permits encoded CRLF in the message body only.
        address, fields = target.split("?", 1)
        fields = re.sub(
            r"(?:^|&)body=[^&]*",
            lambda match: re.sub("%0d%0a", "_", match.group(), flags=re.I),
            fields,
            flags=re.I,
        )
        return address + "?" + fields
    return target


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
        target = _removal_candidate(uri)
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


_ObjectId = tuple[int, int]
_Replacements = dict[_ObjectId, tuple[_ObjectId, pikepdf.Object]]


def _relink_tagged_annotations(document: pikepdf.Pdf, replacements: _Replacements) -> None:
    """Follow only forward structure edges. Never edit shared references in place."""
    root = document.Root.get("/StructTreeRoot")
    if (
        not isinstance(root, pikepdf.Dictionary)
        or not root.is_indirect
        or root.get("/Type") != pikepdf.Name.StructTreeRoot
    ):
        return
    pending: list[pikepdf.Object] = [root]
    # Defer writes until the forward walk rules out duplicate structure paths.
    updates: list[tuple[pikepdf.Object, pikepdf.Object]] = []
    seen = {root.objgen}
    while pending:
        owner = pending.pop()
        kids = owner.get("/K")
        if isinstance(kids, pikepdf.Array):
            if kids.is_indirect:
                if kids.objgen in seen:
                    return
                seen.add(kids.objgen)
            children = [kids[i] for i in range(len(kids))]
        elif isinstance(kids, pikepdf.Dictionary):
            children = [kids]
        else:
            continue
        changed = False
        for index, child in enumerate(children):
            if not isinstance(child, pikepdf.Dictionary):
                continue
            if child.get("/Type", pikepdf.Name.StructElem) == pikepdf.Name.StructElem:
                if child.is_indirect:
                    if child.objgen in seen:
                        return
                    seen.add(child.objgen)
                parent = child.get("/P")
                if (
                    child.is_indirect
                    and isinstance(child.get("/S"), pikepdf.Name)
                    and isinstance(parent, pikepdf.Dictionary)
                    and parent.objgen == owner.objgen
                ):
                    pending.append(child)
                continue
            if (
                owner is root
                or owner.get("/S") != pikepdf.Name.Link
                or child.get("/Type") != pikepdf.Name.OBJR
                or set(child.keys()) - {"/Type", "/Obj", "/Pg"}
            ):
                continue
            original = child.get("/Obj")
            if not isinstance(original, pikepdf.Dictionary) or not original.is_indirect:
                continue
            match = replacements.pop(original.objgen, None)
            if match is None:
                continue
            page_id, clean = match
            # /Pg on an OBJR takes precedence for links spanning several pages.
            page = child.get("/Pg", owner.get("/Pg"))
            if not isinstance(page, pikepdf.Dictionary) or page.objgen != page_id:
                continue
            # Preserve the structure element's identity for /P and /ParentTree.
            # An unrelated reference to the old /K array or OBJR must still fail.
            ref = pikepdf.Dictionary(dict(child.items()))
            ref["/Obj"] = clean
            children[index] = document.make_indirect(ref) if child.is_indirect else ref
            changed = True
        if changed:
            updated = pikepdf.Array(children) if isinstance(kids, pikepdf.Array) else children[0]
            updates.append((owner, updated))
    for owner, updated in updates:
        owner["/K"] = updated


def _strip_uri_links(document: pikepdf.Pdf) -> bool:
    removed = False
    replacements: _Replacements = {}
    for page in document.pages:
        page_id = page.obj.objgen
        annotations = page.obj.get("/Annots")
        if not isinstance(annotations, pikepdf.Array):
            continue
        retained = [annotations[index] for index in range(len(annotations))]
        changed = False
        for index, annotation in enumerate(retained):
            if not _is_ordinary_uri_link(annotation):
                continue
            parent = annotation.get("/P")
            if (annotation.is_indirect and annotation.objgen in replacements) or (
                parent is not None
                and (not isinstance(parent, pikepdf.Dictionary) or parent.objgen != page_id)
            ):
                # Keep the ambiguous reference visible to the full graph check.
                continue
            # The original stays intact for detection of unexpected sharing.
            clean = pikepdf.Dictionary(
                {key: value for key, value in annotation.items() if key != "/A"}
            )
            retained[index] = document.make_indirect(clean) if annotation.is_indirect else clean
            if annotation.is_indirect:
                replacements[annotation.objgen] = (page_id, retained[index])
            changed = True
        if changed:
            page.obj["/Annots"] = pikepdf.Array(retained)
            removed = True
    if replacements:
        _relink_tagged_annotations(document, replacements)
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
