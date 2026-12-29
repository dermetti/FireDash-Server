# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Real synthetic PDFs; process execution is mocked unless explicitly marked native."""

import hashlib
import json
import shutil
import stat
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pikepdf
import pytest

from apps.reference_data import pdf_worker
from apps.reference_data.pdf_validation import PdfValidationError, validate_pdf
from apps.reference_data.tests.test_pdf_validation import write_pdf


@pytest.fixture
def job(tmp_path, monkeypatch):
    source, output = tmp_path / "input.pdf", tmp_path / "sanitized.pdf"
    write_pdf(source)
    (tmp_path / "request.json").write_text(
        json.dumps(
            {
                "strict": True,
                "max_input_bytes": 1000000,
                "max_output_bytes": 1000000,
                "max_pages": 500,
            }
        )
    )
    monkeypatch.setattr("apps.reference_data.pdf_validation._validate_mime", lambda path: None)
    return source, output


def test_worker_checks_real_input_and_normalized_output(job, monkeypatch):
    source, output = job
    run = Mock(side_effect=lambda *a, **kw: shutil.copyfile(source, output))
    monkeypatch.setattr(pdf_worker.subprocess, "run", run)
    assert pdf_worker.process(source, output) == (
        f"OK {output.stat().st_size} 1 {hashlib.sha256(output.read_bytes()).hexdigest()}"
    )
    assert run.call_args.args[0][:4] == [
        "/usr/bin/qpdf",
        "--deterministic-id",
        "--object-streams=disable",
        "--warning-exit-0",
    ]
    assert run.call_args.kwargs["check"] is True
    assert run.call_args.kwargs["timeout"] == 45


@pytest.mark.parametrize("stage", ["input", "output"])
def test_strict_syntax_warnings_reject_at_both_boundaries(job, monkeypatch, stage):
    source, output = job
    checker = Mock(side_effect=[True] if stage == "input" else [False, True])
    monkeypatch.setattr("apps.reference_data.pdf_validation._has_syntax_problems", checker)
    run = Mock(side_effect=lambda *a, **kw: shutil.copyfile(source, output))
    monkeypatch.setattr(pdf_worker.subprocess, "run", run)
    assert pdf_worker.process(source, output) == "ERR content malformed_pdf"
    assert checker.call_count == (1 if stage == "input" else 2)
    assert run.call_count == (0 if stage == "input" else 1)


@pytest.mark.parametrize("stage", ["input", "output"])
def test_positive_content_rejection_at_both_boundaries(job, monkeypatch, stage):
    source, output = job

    def action_pdf(path):
        with pikepdf.new() as document:
            document.add_blank_page()
            document.Root["/OpenAction"] = pikepdf.Dictionary(S=pikepdf.Name("/Launch"))
            document.save(path)

    if stage == "input":
        action_pdf(source)
    run = Mock(side_effect=lambda *a, **kw: action_pdf(output))
    monkeypatch.setattr(pdf_worker.subprocess, "run", run)
    assert pdf_worker.process(source, output) == "ERR content prohibited_pdf_content scripts"
    assert run.call_count == (0 if stage == "input" else 1)


@pytest.mark.parametrize(
    "error",
    [
        subprocess.CalledProcessError(2, "/usr/bin/qpdf"),
        subprocess.CalledProcessError(3, "/usr/bin/qpdf"),
        subprocess.TimeoutExpired("/usr/bin/qpdf", 45),
        OSError("I/O failure"),
        MemoryError(),
    ],
)
def test_ambiguous_process_failures_never_become_content_rejection(job, monkeypatch, error):
    monkeypatch.setattr(pdf_worker.subprocess, "run", Mock(side_effect=error))
    with pytest.raises(type(error)):
        pdf_worker.process(*job)
    assert not (job[1].parent / "result.txt").exists()


@pytest.mark.parametrize("error", [MemoryError(), OSError("I/O failure")])
def test_native_parser_operational_failures_are_not_content_rejections(job, monkeypatch, error):
    monkeypatch.setattr(pikepdf, "open", Mock(side_effect=error))
    with pytest.raises(type(error)):
        pdf_worker.process(*job)


def test_strict_and_recovery_policy_are_preserved(job, monkeypatch):
    source, output = job
    content = source.read_bytes()
    start = content.index(b"startxref\n") + len(b"startxref\n")
    end = content.index(b"\n", start)
    source.write_bytes(content[:start] + b"0" + content[end:])
    run = Mock(side_effect=lambda *a, **kw: write_pdf(output))
    monkeypatch.setattr(pdf_worker.subprocess, "run", run)
    assert pdf_worker.process(source, output) == "ERR content malformed_pdf"
    run.assert_not_called()
    policy_path = output.parent / "request.json"
    policy = json.loads(policy_path.read_text())
    policy["strict"] = False
    policy_path.write_text(json.dumps(policy))
    assert pdf_worker.process(source, output).startswith("OK ")


def test_worker_refuses_root_before_inspection(monkeypatch):
    monkeypatch.setattr(pdf_worker.os, "geteuid", lambda: 0, raising=False)
    process = Mock()
    monkeypatch.setattr(pdf_worker, "process", process)
    with pytest.raises(RuntimeError, match="root"):
        pdf_worker.main()
    process.assert_not_called()


def test_successful_worker_publishes_bounded_metadata(job, monkeypatch):
    source, output = job
    monkeypatch.setattr(pdf_worker.os, "geteuid", lambda: 1001, raising=False)
    monkeypatch.setattr(pdf_worker, "INPUT", source)
    monkeypatch.setattr(pdf_worker, "OUTPUT", output)
    monkeypatch.setattr(
        pdf_worker.subprocess, "run", lambda *a, **kw: shutil.copyfile(source, output)
    )
    pdf_worker.main()
    result = (output.parent / "result.txt").read_bytes()
    assert result.startswith(b"OK ") and result.endswith(b"\n") and len(result) <= 128


def test_failed_worker_never_publishes_a_content_result(job, monkeypatch):
    source, output = job
    monkeypatch.setattr(pdf_worker.os, "geteuid", lambda: 1001, raising=False)
    monkeypatch.setattr(pdf_worker, "INPUT", source)
    monkeypatch.setattr(pdf_worker, "OUTPUT", output)
    monkeypatch.setattr(pdf_worker.subprocess, "run", Mock(side_effect=MemoryError()))
    with pytest.raises(MemoryError):
        pdf_worker.main()
    assert not (output.parent / "result.txt").exists()


@pytest.mark.parametrize("policy", [b"null", b"[]", b"{}", b"x" * 257])
def test_invalid_policy_fails_before_native_inspection(job, monkeypatch, policy):
    (job[1].parent / "request.json").write_bytes(policy)
    inspect = Mock()
    monkeypatch.setattr(pdf_worker, "_prepare_input", inspect)
    with pytest.raises(ValueError):
        pdf_worker.process(*job)
    inspect.assert_not_called()


def test_native_qpdf_pipeline_when_available(job, monkeypatch):
    qpdf = shutil.which("qpdf")
    if qpdf is None:
        pytest.skip("native qpdf executable unavailable; Debian/systemd acceptance remains pending")
    monkeypatch.setattr(pdf_worker, "QPDF", str(Path(qpdf)))
    assert pdf_worker.process(*job).startswith("OK ")


def _web_action():
    return pikepdf.Dictionary(S=pikepdf.Name.URI, URI="https://example.test/plan?q=1#where")


def _file_action():
    return pikepdf.Dictionary(
        S=pikepdf.Name.URI, URI="file://files.example.invalid/templates/www.example.test"
    )


def _link(**entries):
    return pikepdf.Dictionary(
        Type=pikepdf.Name.Annot,
        Subtype=pikepdf.Name.Link,
        Rect=pikepdf.Array([12, 24, 132, 48]),
        **entries,
    )


def test_native_qpdf_removes_multiple_uri_links_and_preserves_page_content(job, monkeypatch):
    qpdf = shutil.which("qpdf")
    if qpdf is None:
        pytest.skip("native qpdf executable unavailable; Debian/systemd acceptance remains pending")
    monkeypatch.setattr(pdf_worker, "QPDF", qpdf)
    source, output = job
    drawing = b"0.15 0.3 0.6 rg 30 55 110 75 re f\nBT /F1 14 Tf 40 95 Td (Plan) Tj ET\n"
    appearance = b"0 0 1 RG 0 0 120 24 re S\n"
    with pikepdf.new() as document:
        page = document.add_blank_page(page_size=(360, 540))
        target = document.add_blank_page(page_size=(440, 620))
        page.obj["/CropBox"] = pikepdf.Array([10, 20, 350, 520])
        page.obj["/Rotate"] = 90
        page.obj["/Contents"] = document.make_stream(drawing)
        page.obj["/Resources"] = pikepdf.Dictionary(
            Font=pikepdf.Dictionary(
                F1=pikepdf.Dictionary(
                    Type=pikepdf.Name.Font,
                    Subtype=pikepdf.Name.Type1,
                    BaseFont=pikepdf.Name.Helvetica,
                )
            )
        )
        normal_appearance = document.make_stream(
            appearance,
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Form,
            BBox=pikepdf.Array([0, 0, 120, 24]),
        )
        web = _web_action()
        web["/Type"] = pikepdf.Name.Action
        web["/IsMap"] = False
        target.obj["/Annots"] = pikepdf.Array(
            [_link(A=pikepdf.Dictionary(S=pikepdf.Name.URI, URI="http://example.test/plan"))]
        )
        destination = pikepdf.Array([target.obj, pikepdf.Name.Fit])
        page.obj["/Annots"] = document.make_indirect(
            pikepdf.Array(
                [
                    document.make_indirect(
                        _link(
                            A=document.make_indirect(web),
                            AP=pikepdf.Dictionary(N=normal_appearance),
                        )
                    ),
                    _link(A=_file_action(), AP=pikepdf.Dictionary(N=normal_appearance)),
                    _link(Dest=destination),
                    _link(A=pikepdf.Dictionary(S=pikepdf.Name.GoTo, D=destination)),
                ]
            )
        )
        document.save(source)
    original = source.read_bytes()
    with pytest.raises(PdfValidationError) as rejected:
        validate_pdf(source, strict=True)
    assert rejected.value.code == "prohibited_pdf_content"

    status, size, pages, digest, cleanup = pdf_worker.process(source, output).split()
    assert status == "OK" and cleanup == "cleaned"
    assert int(size) == output.stat().st_size
    assert (int(size), int(pages), digest) == validate_pdf(output, strict=True)
    assert pages == "2"
    assert source.read_bytes() == original
    assert digest == hashlib.sha256(output.read_bytes()).hexdigest()
    assert digest != hashlib.sha256(original).hexdigest()
    assert set(output.parent.iterdir()) == {source, output, output.parent / "request.json"}
    with pikepdf.open(output) as sanitized:
        page, target = sanitized.pages
        assert page.obj.MediaBox == pikepdf.Array([0, 0, 360, 540])
        assert page.obj.CropBox == pikepdf.Array([10, 20, 350, 520])
        assert page.obj.Rotate == 90
        assert target.obj.MediaBox == pikepdf.Array([0, 0, 440, 620])
        assert page.obj.Contents.read_bytes() == drawing
        assert page.obj.Resources.Font.F1.BaseFont == pikepdf.Name.Helvetica
        annotations = page.obj.Annots
        assert len(annotations) == 4
        assert "/A" not in target.obj.Annots[0]
        for link in (annotations[0], annotations[1]):
            assert "/A" not in link
            assert link.Type == pikepdf.Name.Annot
            assert link.Subtype == pikepdf.Name.Link
            assert link.Rect == pikepdf.Array([12, 24, 132, 48])
            assert link.AP.N.read_bytes() == appearance
        assert annotations[2].Dest[0].objgen == target.obj.objgen
        internal_action = annotations[3]
        assert internal_action.A.S == pikepdf.Name.GoTo
        assert internal_action.A.D[0].objgen == target.obj.objgen


@pytest.mark.parametrize("make_action", [_web_action, _file_action], ids=["https", "file"])
@pytest.mark.parametrize(
    "case",
    [
        "mixed-javascript",
        "nested-embedded-files",
        "chained-javascript",
        "chained-launch",
        "chained-external-document",
        "chained-internal",
        "cyclic-chain",
        "non-string-target",
        "relative-target",
        "relative-file-target",
        "unsupported-scheme",
        "invalid-port",
        "space-in-target",
        "user-information",
        "unexpected-action-key",
        "invalid-action-type",
        "image-map",
        "open-action",
        "catalog-uri",
        "additional-action",
        "also-has-additional-action",
        "also-has-destination",
        "wrong-subtype",
        "shared-action",
        "shared-annotation",
        "shared-annotation-array",
    ],
)
def test_unsupported_uri_and_other_prohibited_content_are_rejected(
    job, monkeypatch, case, make_action
):
    source, output = job
    with pikepdf.new() as document:
        page = document.add_blank_page()
        action = document.make_indirect(make_action())
        link = document.make_indirect(_link(A=action))
        page.obj["/Annots"] = document.make_indirect(pikepdf.Array([link]))
        match case:
            case "mixed-javascript":
                document.Root["/OpenAction"] = pikepdf.Dictionary(S=pikepdf.Name.JavaScript)
            case "nested-embedded-files":
                action["/Other"] = pikepdf.Dictionary(EmbeddedFiles=pikepdf.Dictionary())
            case "chained-javascript":
                action["/Next"] = pikepdf.Array([pikepdf.Dictionary(S=pikepdf.Name.JavaScript)])
            case "chained-launch":
                action["/Next"] = pikepdf.Dictionary(S=pikepdf.Name.Launch)
            case "chained-external-document":
                action["/Next"] = pikepdf.Dictionary(S=pikepdf.Name.GoToR)
            case "chained-internal":
                action["/Next"] = pikepdf.Dictionary(
                    S=pikepdf.Name.GoTo, D=pikepdf.Array([page.obj, pikepdf.Name.Fit])
                )
            case "cyclic-chain":
                action["/Next"] = action
            case "non-string-target":
                action["/URI"] = pikepdf.Array([action.URI])
            case "relative-target":
                action["/URI"] = "relative.pdf"
            case "relative-file-target":
                action["/URI"] = "file:synthetic.pdf"
            case "unsupported-scheme":
                action["/URI"] = "custom://example.test/plan"
            case "invalid-port":
                action["/URI"] = str(action.URI).replace("://", "://example.invalid:bad/", 1)
            case "space-in-target":
                action["/URI"] = str(action.URI) + " invalid"
            case "user-information":
                action["/URI"] = str(action.URI).replace("://", "://synthetic@", 1)
            case "unexpected-action-key":
                action["/Other"] = True
            case "invalid-action-type":
                link["/A"] = pikepdf.Array([action])
            case "image-map":
                action["/IsMap"] = True
            case "open-action":
                del page.obj["/Annots"]
                document.Root["/OpenAction"] = action
            case "catalog-uri":
                document.Root["/URI"] = pikepdf.Dictionary(Base=action.URI)
            case "additional-action":
                del link["/A"]
                link["/AA"] = pikepdf.Dictionary(E=action)
            case "also-has-additional-action":
                link["/AA"] = pikepdf.Dictionary(
                    E=pikepdf.Dictionary(
                        S=pikepdf.Name.GoTo, D=pikepdf.Array([page.obj, pikepdf.Name.Fit])
                    )
                )
            case "also-has-destination":
                link["/Dest"] = pikepdf.Array([page.obj, pikepdf.Name.Fit])
            case "wrong-subtype":
                link["/Subtype"] = pikepdf.Name.Text
            case "shared-action":
                document.Root["/OpenAction"] = action
            case "shared-annotation":
                document.Root["/Other"] = link
            case "shared-annotation-array":
                document.Root["/Other"] = page.obj.Annots
        document.save(source)
    run = Mock()
    monkeypatch.setattr(pdf_worker.subprocess, "run", run)
    category = {
        "mixed-javascript": "scripts",
        "nested-embedded-files": "attachments",
        "chained-javascript": "scripts",
        "chained-launch": "scripts",
    }.get(case, "actions")
    assert pdf_worker.process(source, output) == f"ERR content prohibited_pdf_content {category}"
    run.assert_not_called()
    assert not output.exists()


def test_uri_rewrite_failure_cleans_intermediate_and_has_no_content_result(job, monkeypatch):
    source, output = job
    with pikepdf.new() as document:
        page = document.add_blank_page()
        page.obj["/Annots"] = pikepdf.Array([_link(A=_web_action())])
        document.save(source)

    def fail_save(document, stream, **kwargs):
        stream.write(b"synthetic partial rewrite")
        raise pikepdf.PdfError("private synthetic parser diagnostic")

    monkeypatch.setattr(pikepdf.Pdf, "save", fail_save)
    normalize = Mock()
    monkeypatch.setattr(pdf_worker.subprocess, "run", normalize)
    with pytest.raises(RuntimeError, match="could not write the intermediate file"):
        pdf_worker.process(source, output)
    normalize.assert_not_called()
    assert set(output.parent.iterdir()) == {source, output.parent / "request.json"}


@pytest.mark.parametrize("fail", [False, True])
def test_uri_intermediate_is_private_and_removed_after_normalization(job, monkeypatch, fail):
    source, output = job
    with pikepdf.new() as document:
        page = document.add_blank_page()
        page.obj["/Annots"] = pikepdf.Array([_link(A=_web_action())])
        document.save(source)

    def normalize(command, **kwargs):
        intermediate = Path(command[-2])
        assert intermediate.parent == output.parent
        assert intermediate not in {source, output}
        assert stat.S_IMODE(intermediate.stat().st_mode) == 0o600
        with pikepdf.open(intermediate) as prepared:
            assert "/A" not in prepared.pages[0].obj.Annots[0]
        if fail:
            raise subprocess.CalledProcessError(2, command)
        shutil.copyfile(intermediate, output)

    monkeypatch.setattr(pdf_worker.subprocess, "run", normalize)
    if fail:
        with pytest.raises(subprocess.CalledProcessError):
            pdf_worker.process(source, output)
    else:
        assert pdf_worker.process(source, output).startswith("OK ")
    assert set(output.parent.iterdir()) == {
        source,
        output.parent / "request.json",
        *([output] if not fail else []),
    }


def test_output_remains_strict_when_input_recovery_is_enabled(job, monkeypatch):
    source, output = job
    policy_path = output.parent / "request.json"
    policy = json.loads(policy_path.read_text())
    policy_path.write_text(json.dumps(policy | {"strict": False}))
    checker = Mock(return_value=["structural warning"])
    monkeypatch.setattr("apps.reference_data.pdf_validation._has_syntax_problems", checker)
    monkeypatch.setattr(
        pdf_worker.subprocess, "run", lambda *args, **kwargs: shutil.copyfile(source, output)
    )
    assert pdf_worker.process(source, output) == "ERR content malformed_pdf"
    checker.assert_called_once()


def test_missing_mime_dependency_is_infrastructure_failure(job, monkeypatch):
    import apps.reference_data.pdf_validation as policy

    # Exercise the real MIME function, independent of host libmagic availability.
    monkeypatch.undo()
    from unittest.mock import patch

    with patch.dict("sys.modules", {"magic": None}), pytest.raises(RuntimeError):
        policy.validate_pdf(
            job[0], max_input_bytes=1000000, max_output_bytes=1000000, max_pages=500
        )


@pytest.mark.parametrize(
    "targets",
    [
        ["https://example.invalid"] * 36
        + ["http://example.invalid"] * 9
        + ["mailto:test@example.invalid"] * 2,
        [
            "MaIlTo:test@example.invalid?subject=Test%20A&body=Hallo%2C%20Welt",
            "TEL:+491234;ext=2",
            "sms:+491234?body=Test%20A",
            "fax:+491234",
            "geo:52.1,10.2;u=3",
            "FtP://example.invalid/a",
            "ftps://example.invalid:990/a",
            "file:///synthetic.pdf",
            "FiLe:/folder/a%20b.pdf",
            "file://localhost/C:/a.pdf",
        ],
        [],
    ],
    ids=["reported-67-pages", "mixed", "visible-text-only"],
)
def test_native_contact_links(job, targets, monkeypatch):
    qpdf = shutil.which("qpdf")
    if not qpdf:
        pytest.skip("native qpdf unavailable")
    monkeypatch.setattr(pdf_worker, "QPDF", qpdf)
    source, output = job
    pages = 67 if len(targets) == 47 else 1
    streams = []
    with pikepdf.new() as document:
        for i in range(pages):
            page = document.add_blank_page()
            text = f"BT /F1 14 Tf 40 95 Td (Plan {i} test@example.invalid) Tj ET\n".encode()
            streams.append(text)
            page.obj["/Contents"] = document.make_stream(text)
            page.obj["/Resources"] = pikepdf.Dictionary(
                Font=pikepdf.Dictionary(
                    F1=pikepdf.Dictionary(
                        Type=pikepdf.Name.Font,
                        Subtype=pikepdf.Name.Type1,
                        BaseFont=pikepdf.Name.Helvetica,
                    )
                )
            )
            page.obj["/Annots"] = pikepdf.Array(
                [
                    _link(A=pikepdf.Dictionary(S=pikepdf.Name.URI, URI=target))
                    for target in targets[i::pages]
                ]
            )
        document.save(source, min_version="1.7")
    result = pdf_worker.process(source, output)
    size, count, digest = validate_pdf(output, strict=True)
    assert count == pages
    assert result == f"OK {size} {count} {digest}" + (" cleaned" if targets else "")
    with pikepdf.open(output) as sanitized:
        assert [p.obj.Contents.read_bytes() for p in sanitized.pages] == streams
        annotations = [
            p.obj.Annots[index] for p in sanitized.pages for index in range(len(p.obj.Annots))
        ]
        assert len(annotations) == len(targets)
        assert all("/A" not in a for a in annotations)


@pytest.mark.parametrize(
    "target",
    [
        "mailto:invalid",
        "tel:invalid",
        "sms:////123",
        "geo:not-coordinates",
        "mailto:",
        "mailto://host",
        "tel:",
        "sms:?body=x",
        "file:relative",
        "file:////ambiguous",
        "ftp://user@host",
        "ftps://host:",
        "mailto:test%0A@example.invalid",
        "geo:1,%zz",
        "fax:123%",
    ],
)
def test_ambiguous_contact_targets(target):
    assert not pdf_worker._is_ordinary_uri_link(
        _link(A=pikepdf.Dictionary(S=pikepdf.Name.URI, URI=target))
    )


@pytest.mark.parametrize(
    ("name", "category"),
    [
        ("/AF", " attachments"),
        ("/EF", " attachments"),
        ("/EmbeddedFile", " attachments"),
        ("/EmbeddedFiles", " attachments"),
        ("/XFA", " forms"),
        ("/RichMedia", " media"),
        ("/Sound", " media"),
        ("/Movie", " media"),
        ("/Collection", ""),
    ],
)
def test_bounded_content_reason_with_removable_link(job, name, category):
    source, output = job
    with pikepdf.new() as document:
        page = document.add_blank_page()
        page.obj["/Annots"] = pikepdf.Array([_link(A=_web_action())])
        document.Root[name] = pikepdf.Dictionary()
        document.save(source)
    assert pdf_worker.process(source, output) == f"ERR content prohibited_pdf_content{category}"
    assert not output.exists()
