# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Debian container regression, executed as a disposable non-root identity.

Uses the installed production worker unchanged, without systemd or Django.
Host-level namespace, broker and credential acceptance remains mandatory.
"""

import hashlib
import io
import json
import os
import re
import runpy

# Only fixed native worker and qpdf commands are executed.
import subprocess  # nosec B404
from pathlib import Path

import magic
import pikepdf

HELPERS = Path("/usr/local/lib/fire-backend/pdf")
JOB = Path("/run/fire-pdf-sanitizer")


def main() -> None:
    assert os.geteuid() != 0, "native PDF parsing must not run as root"
    print(f"System pikepdf runtime: {pikepdf.__version__}", flush=True)
    benign, encrypted, active = io.BytesIO(), io.BytesIO(), io.BytesIO()
    with pikepdf.new() as document:
        document.add_blank_page()
        document.save(benign)
        document.save(encrypted, encryption=pikepdf.Encryption(owner="test", user="test", R=6))
        # A name value without a prohibited dictionary key must be rejected.
        document.Root["/OpenAction"] = pikepdf.Dictionary(
            Next=pikepdf.Array([pikepdf.Dictionary(S=pikepdf.Name("/Launch"))])
        )
        document.save(active)
    contact, tagged = io.BytesIO(), io.BytesIO()
    linked, chained = io.BytesIO(), io.BytesIO()
    file_linked, file_chained = io.BytesIO(), io.BytesIO()
    drawing = b"0.15 0.3 0.6 rg 30 55 110 75 re f\n"
    with pikepdf.new() as document:
        page = document.add_blank_page(page_size=(360, 540))
        page.obj["/CropBox"] = pikepdf.Array([10, 20, 350, 520])
        page.obj["/Rotate"] = 90
        page.obj["/Contents"] = document.make_stream(drawing)
        uri = document.make_indirect(
            pikepdf.Dictionary(S=pikepdf.Name.URI, URI="https://example.test/plan")
        )
        page.obj["/Annots"] = pikepdf.Array(
            [
                document.make_indirect(
                    pikepdf.Dictionary(
                        Subtype=pikepdf.Name.Link, Rect=pikepdf.Array([12, 24, 132, 48]), A=uri
                    )
                ),
                pikepdf.Dictionary(
                    Subtype=pikepdf.Name.Link,
                    Rect=pikepdf.Array([12, 60, 132, 84]),
                    Dest=pikepdf.Array([page.obj, pikepdf.Name.Fit]),
                ),
            ]
        )
        document.save(linked)
        uri["/Next"] = pikepdf.Array([pikepdf.Dictionary(S=pikepdf.Name.JavaScript)])
        document.save(chained)
        del uri["/Next"]
        uri["/URI"] = "file://files.example.invalid/templates/www.example.test"
        document.save(file_linked)
        uri["/URI"] = "mailto:test@example.invalid"
        document.save(contact)
        uri["/URI"] = "file://files.example.invalid/templates/www.example.test"
        uri["/Next"] = pikepdf.Dictionary(
            S=pikepdf.Name.GoTo, D=pikepdf.Array([page.obj, pikepdf.Name.Fit])
        )
        document.save(file_chained)
        del uri["/Next"]
        uri["/URI"] = "https://example.invalid/Pläne 1.pdf"
        root = document.make_indirect(pikepdf.Dictionary(Type=pikepdf.Name.StructTreeRoot))
        document.Root["/StructTreeRoot"] = root
        link = page.obj.Annots[0]
        link["/StructParent"] = 0
        ref = pikepdf.Dictionary(Type=pikepdf.Name.OBJR, Obj=link)
        element = document.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.StructElem, S=pikepdf.Name.Link, P=root, Pg=page.obj, K=ref
            )
        )
        root["/K"] = element
        root["/ParentTree"] = pikepdf.Dictionary(Nums=pikepdf.Array([0, element]))
        document.save(tagged, min_version="1.7")
    content = benign.getvalue()
    start = content.index(b"startxref\n") + len(b"startxref\n")
    end = content.index(b"\n", start)
    recoverable = content[:start] + b"0" + content[end:]
    validate = runpy.run_path(str(HELPERS / "pdf_validation.py"))["validate_pdf"]
    limits = {"max_input_bytes": 1000000, "max_output_bytes": 1000000, "max_pages": 10}
    output = JOB / "output" / "sanitized.pdf"
    result_path = output.parent / "result.txt"
    for strict in (False, True):
        for label, data, rejection in (
            ("benign", content, None),
            ("non-PDF", b"not a PDF", "invalid_pdf_signature"),
            ("malformed", b"%PDF-1.7\ninvalid structure\n%%EOF\n", "malformed_pdf"),
            ("encrypted", encrypted.getvalue(), "encrypted_pdf"),
            ("prohibited-action", active.getvalue(), "prohibited_pdf_content scripts"),
            ("ordinary-uri-link", linked.getvalue(), None),
            ("ordinary-contact-link", contact.getvalue(), None),
            ("ordinary-tagged-link", tagged.getvalue(), None),
            ("chained-uri-link", chained.getvalue(), "prohibited_pdf_content scripts"),
            ("ordinary-file-uri-link", file_linked.getvalue(), None),
            ("chained-file-uri-link", file_chained.getvalue(), "prohibited_pdf_content actions"),
            ("recoverable-xref", recoverable, "malformed_pdf" if strict else None),
        ):
            output.unlink(missing_ok=True)
            result_path.unlink(missing_ok=True)
            source = JOB / "input.pdf"
            source.write_bytes(data)
            assert magic.from_file(str(source), mime=True) == (
                "text/plain" if label == "non-PDF" else "application/pdf"
            )
            (output.parent / "request.json").write_text(
                json.dumps({"strict": strict, **limits}), encoding="ascii"
            )
            # Fixed root-owned worker; no supplied commands.
            subprocess.run(  # nosec B603
                ["/usr/bin/python3", "-I", str(HELPERS / "pdf_worker.py")],
                check=True,
                timeout=60,
            )
            result = result_path.read_bytes()
            assert len(result) <= 128 and result.endswith(b"\n")
            if rejection:
                assert result == f"ERR content {rejection}\n".encode("ascii"), (label, result)
                assert not output.exists(), label
            else:
                assert re.fullmatch(rb"OK [1-9][0-9]* 1 [0-9a-f]{64}( cleaned)?\n", result), result
                # Reopen normalized output through the shared strict policy,
                # and compare every reported field to actual output contents.
                size, pages, digest = validate(output, strict=True, **limits)
                cleanup = " cleaned" if label.startswith("ordinary-") else ""
                assert result == f"OK {size} {pages} {digest}{cleanup}\n".encode("ascii")
                assert digest == hashlib.sha256(output.read_bytes()).hexdigest()
                assert output.read_bytes() != data, "qpdf must actually normalize the input"
                if cleanup:
                    assert source.read_bytes() == data
                    with pikepdf.open(output) as sanitized:
                        page_object = sanitized.pages[0].obj
                        assert page_object.MediaBox == pikepdf.Array([0, 0, 360, 540])
                        assert page_object.CropBox == pikepdf.Array([10, 20, 350, 520])
                        assert page_object.Rotate == 90
                        assert page_object.Contents.read_bytes() == drawing
                        assert len(page_object.Annots) == 2
                        assert "/A" not in page_object.Annots[0]
                        assert page_object.Annots[0].Subtype == pikepdf.Name.Link
                        assert page_object.Annots[0].Rect == pikepdf.Array([12, 24, 132, 48])
                        assert page_object.Annots[1].Dest[0].objgen == page_object.objgen
                        if label == "ordinary-tagged-link":
                            obj = sanitized.Root.StructTreeRoot.K.K.Obj
                            assert obj.objgen == page_object.Annots[0].objgen != (0, 0)
                            assert "/A" not in obj
                # Fixed qpdf executable and synthetic output.
                subprocess.run(  # nosec B603
                    ["/usr/bin/qpdf", "--check", str(output)], check=True, timeout=15
                )
            print(f"PASS: {'strict' if strict else 'recovery'}: {label}", flush=True)


if __name__ == "__main__":
    main()
