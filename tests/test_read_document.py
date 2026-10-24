import json
import zipfile
from io import BytesIO

import httpx
import pytest
from pypdf import PdfReader

from harness.config import LLMConfig
from harness.permissions import Permissions
from harness.tools import ToolRegistry, default_registry
from harness.tools.ocr import MistralOcr
from harness.tools.read_document import PAGE_CHARS, OCR_PAGES, ReadDocument


def make_pdf(pages: list[str]) -> bytes:
    """A real PDF, one page per string. An empty string is a page with no text layer (a scan)."""
    n = len(pages)
    objs = [b"<</Type/Catalog/Pages 2 0 R>>",
            b"<</Type/Pages/Kids[%s]/Count %d>>" % (b" ".join(b"%d 0 R" % (3 + 2 * i) for i in range(n)), n)]
    for i, text in enumerate(pages):
        objs.append(b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 100]/Contents %d 0 R"
                    b"/Resources<</Font<</F1 %d 0 R>>>>>>" % (4 + 2 * i, 3 + 2 * n))
        stream = f"BT /F1 12 Tf 10 50 Td ({text}) Tj ET".encode() if text else b""
        objs.append(b"<</Length %d>>\nstream\n" % len(stream) + stream + b"\nendstream")
    objs.append(b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>")
    out, offsets = b"%PDF-1.4\n", []
    for i, obj in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + obj + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1) + b"".join(b"%010d 00000 n \n" % o for o in offsets)
    return out + b"trailer\n<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % (len(objs) + 1, xref)


def make_docx(paragraphs: list[str]) -> bytes:
    w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        z.writestr("word/document.xml", f'<w:document xmlns:w="{w}"><w:body>{body}</w:body></w:document>')
    return buffer.getvalue()


class FakeOcr:
    def __init__(self):
        self.calls = []

    def transcribe(self, pdf):
        self.calls.append(len(PdfReader(BytesIO(pdf)).pages))
        return "# scanned text", 0.01


def run(tmp_path, args, ocr=None):
    registry = ToolRegistry([ReadDocument(tmp_path, ocr)])
    return registry.run("read_document", json.dumps(args))


def test_reads_the_text_layer_of_a_pdf(tmp_path):
    (tmp_path / "cv.pdf").write_bytes(make_pdf(["Hello CV page one", "Second page text here"]))
    r = run(tmp_path, {"path": "cv.pdf"})
    assert r.ok
    assert "[cv.pdf | pages 1-2 of 2]" in r.output
    assert "--- page 1 ---\nHello CV page one" in r.output and "Second page text here" in r.output


def test_long_documents_come_in_pieces(tmp_path):
    (tmp_path / "long.pdf").write_bytes(make_pdf([f"page {i} " + "x" * 5000 for i in range(1, 6)]))
    first = run(tmp_path, {"path": "long.pdf"}).output
    assert "pages 1-2 of 5" in first and "start_page=3" in first
    assert "page 3" in run(tmp_path, {"path": "long.pdf", "start_page": 3}).output
    assert len(first) < PAGE_CHARS + 500


def test_a_scan_is_reported_and_the_model_is_pointed_at_ocr(tmp_path):
    (tmp_path / "scan.pdf").write_bytes(make_pdf(["", ""]))
    out = run(tmp_path, {"path": "scan.pdf"}).output
    assert "probably scanned" in out and "mode='ocr'" in out


def test_ocr_reads_a_batch_of_pages_and_reports_cost_and_the_next_start(tmp_path):
    (tmp_path / "scan.pdf").write_bytes(make_pdf([""] * 7))
    ocr = FakeOcr()
    out = run(tmp_path, {"path": "scan.pdf", "mode": "ocr"}, ocr).output
    assert ocr.calls == [OCR_PAGES]
    assert f"ocr, pages 1-{OCR_PAGES} of 7 | $0.0100" in out and "# scanned text" in out
    assert f"start_page={OCR_PAGES + 1}" in out
    run(tmp_path, {"path": "scan.pdf", "mode": "ocr", "start_page": OCR_PAGES + 1}, ocr)
    assert ocr.calls == [OCR_PAGES, 7 - OCR_PAGES]


def test_ocr_without_a_key_or_for_word_files_is_a_clear_error(tmp_path):
    (tmp_path / "a.pdf").write_bytes(make_pdf([""]))
    (tmp_path / "a.docx").write_bytes(make_docx(["x"]))
    assert "no OpenRouter API key" in run(tmp_path, {"path": "a.pdf", "mode": "ocr"}).output
    assert "for PDFs" in run(tmp_path, {"path": "a.docx", "mode": "ocr"}, FakeOcr()).output


def test_reads_a_docx(tmp_path):
    (tmp_path / "cv.docx").write_bytes(make_docx(["Achref Trabelsi", "AI Engineer"]))
    out = run(tmp_path, {"path": "cv.docx"}).output
    assert "[cv.docx | parts 1-1 of 1]" in out and "Achref Trabelsi\nAI Engineer" in out


def test_absolute_paths_outside_the_workspace_work_but_other_types_do_not(tmp_path):
    work, elsewhere = tmp_path / "work", tmp_path / "downloads"
    work.mkdir(), elsewhere.mkdir()
    (elsewhere / "cv.pdf").write_bytes(make_pdf(["outside text"]))
    (elsewhere / "notes.md").write_text("hi")
    assert "outside text" in run(work, {"path": str(elsewhere / "cv.pdf")}).output
    assert "use `read`" in run(work, {"path": str(elsewhere / "notes.md")}).output
    assert "file not found" in run(work, {"path": "nope.pdf"}).output


def test_corrupt_files_and_pages_past_the_end(tmp_path):
    (tmp_path / "bad.pdf").write_bytes(b"not a pdf")
    (tmp_path / "ok.pdf").write_bytes(make_pdf(["one"]))
    assert not run(tmp_path, {"path": "bad.pdf"}).ok
    assert "only 1 pages" in run(tmp_path, {"path": "ok.pdf", "start_page": 4}).output


def test_text_rules_cover_a_folder_and_ocr_is_its_own_rule(tmp_path):
    tool = ReadDocument(tmp_path)
    text, ocr = tool.Args(path="/x/dl/cv.pdf"), tool.Args(path="/x/dl/cv.pdf", mode="ocr")
    assert tool.scope(text) == "/x/dl" and tool.scope(ocr) == "ocr"
    assert "$0.01" in tool.describe(ocr)


def test_default_registry_only_enables_ocr_with_a_key(tmp_path):
    def tool(config):
        return next(t for t in default_registry(tmp_path, Permissions(), config).tools if t.name == "read_document")

    assert tool(None).ocr is None and tool(LLMConfig()).ocr is None
    assert tool(LLMConfig(api_key="k")).ocr is not None


# ---- the OpenRouter call ---------------------------------------------------------------------

def ocr_with(handler):
    http = httpx.Client(base_url="https://x/api/v1", transport=httpx.MockTransport(handler))
    return MistralOcr(LLMConfig(api_key="k", model="m/x"), http)


def test_ocr_request_uses_the_mistral_plugin_and_returns_text_and_cost():
    seen = []

    def handler(req):
        seen.append(json.loads(req.content))
        body = {"status": "completed", "usage": {"cost": 0.0123},
                "output": [{"type": "reasoning"}, {"type": "message", "content": [{"type": "output_text", "text": " # Hi "}]}]}
        return httpx.Response(200, json=body)

    assert ocr_with(handler).transcribe(make_pdf(["x"])) == ("# Hi", 0.0123)
    sent = seen[0]
    assert sent["plugins"] == [{"id": "file-parser", "pdf": {"engine": "mistral-ocr"}}]
    part = sent["input"][0]["content"][1]
    assert part["type"] == "input_file" and part["file_data"].startswith("data:application/pdf;base64,")


def test_ocr_failures_become_tool_errors():
    from harness.tools.base import ToolError

    with pytest.raises(ToolError, match="HTTP 402"):
        ocr_with(lambda req: httpx.Response(402, text="no credits")).transcribe(b"x")
    with pytest.raises(ToolError, match="cut off"):
        ocr_with(lambda req: httpx.Response(200, json={"status": "incomplete", "output": []})).transcribe(b"x")
