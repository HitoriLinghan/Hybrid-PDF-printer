"""Full ``.docx`` support: converter backends, pipeline and web workbench.

These tests build a *real* OOXML package in memory (ZIP + ``word/document.xml``
with paragraphs, a 3x3 table, OMML maths and an embedded PNG) so the whole
DOCX -> PDF -> SVG / G-code chain is exercised without touching LibreOffice,
Word or WPS.
"""

from __future__ import annotations

import io
import json
import sys
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.docx_converter import (  # noqa: E402
    DOC_BACKENDS,
    SUPPORTED_DOC_EXTENSIONS,
    convert_docx_to_pdf,
    docx_backend_available,
    is_docx_path,
    is_supported_doc_path,
)
from src.models import load_machine_profile, load_pipeline_config  # noqa: E402
from src.pdf_pipeline import convert_pdf  # noqa: E402

# ---------------------------------------------------------------------------
# Fixture document builder
# ---------------------------------------------------------------------------
W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
M_NS = "http://schemas.openxmlformats.org/officeDocument/2006/math"
A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
WP_NS = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
V_NS = "urn:schemas-microsoft-com:vml"

TITLE_TEXT = "机器人关节实验报告 Robotics Lab"
BODY_TEXT = "本实验测量六自由度工业机器人 J1 至 J6 的重复定位精度。"
PAGE2_TEXT = "第二页：结论 Conclusion 200 OK"
MATH_FRACTION = "(a+b)/(c-d)"
MATH_SUPER = "x^2"
TABLE_HEAD = ("关节", "角度", "单位")
TABLE_ROW1 = ("J1", "15.5", "deg")
TABLE_ROW2 = ("J2", "-30.0", "deg")

#: A4 portrait in twips / the 20 mm margins used by the fixture.
PAGE_W_TWIPS = 11906
PAGE_H_TWIPS = 16838
MARGIN_TWIPS = 1134

EMU_PER_PT = 12700


def _lineart_png(width: int = 360, height: int = 180) -> bytes:
    """A black-on-white line drawing (circles + zigzag) => lineart layer."""

    from PIL import Image, ImageDraw

    image = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)
    draw.line(
        [(10, height - 12), (width * 0.25, 12), (width * 0.5, height - 12), (width * 0.75, 12), (width - 10, height - 12)],
        fill="black",
        width=5,
    )
    draw.ellipse([width * 0.35, height * 0.28, width * 0.65, height * 0.85], outline="black", width=5)
    draw.rectangle([12, 12, width - 12, height - 12], outline="black", width=4)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _run(text: str, *, size_half_pt: Optional[int] = None, bold: bool = False) -> str:
    props = ""
    if size_half_pt or bold:
        inner = ""
        if bold:
            inner += '<w:b/>'
        if size_half_pt:
            inner += f'<w:sz w:val="{size_half_pt}"/><w:szCs w:val="{size_half_pt}"/>'
        props = f"<w:rPr>{inner}</w:rPr>"
    safe = (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )
    return f"<w:r>{props}<w:t xml:space=\"preserve\">{safe}</w:t></w:r>"


def _math_run(text: str) -> str:
    safe = (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )
    return f"<m:r><m:t>{safe}</m:t></m:r>"


def _display_math() -> str:
    """``E = (a+b)/(c-d) + x^2`` built from real OMML fraction / superscript."""

    fraction = (
        "<m:f>"
        "<m:fPr><m:type m:val=\"bar\"/></m:fPr>"
        f"<m:num>{_math_run('a+b')}</m:num>"
        f"<m:den>{_math_run('c-d')}</m:den>"
        "</m:f>"
    )
    superscript = (
        "<m:sSup>"
        f"<m:e>{_math_run('x')}</m:e>"
        f"<m:sup>{_math_run('2')}</m:sup>"
        "</m:sSup>"
    )
    radical = "<m:rad><m:radPr><m:degHide m:val=\"1\"/></m:radPr><m:deg/>" \
        f"<m:e>{_math_run('n')}</m:e></m:rad>"
    body = (
        _math_run("E=")
        + fraction
        + _math_run("+")
        + superscript
        + _math_run("-")
        + radical
    )
    return (
        "<m:oMathPara><m:oMathParaPr><m:jc m:val=\"center\"/></m:oMathParaPr>"
        f"<m:oMath>{body}</m:oMath>"
        "</m:oMathPara>"
    )


def _inline_math() -> str:
    return (
        "<m:oMath>"
        + _math_run("F=")
        + "<m:d><m:e>"
        + _math_run("m1")
        + "</m:e></m:d>"
        + "<m:sSub><m:e>"
        + _math_run("r")
        + "</m:e><m:sub>"
        + _math_run("0")
        + "</m:sub></m:sSub>"
        + "</m:oMath>"
    )


def _paragraph(
    text: str = "",
    *,
    style: str = "Normal",
    align: Optional[str] = None,
    size_half_pt: Optional[int] = None,
    bold: bool = False,
    numbered: bool = False,
    extra_children: str = "",
    page_break: bool = False,
) -> str:
    props = [f'<w:pStyle w:val="{style}"/>']
    if align:
        props.append(f'<w:jc w:val="{align}"/>')
    if numbered:
        props.append("<w:numPr><w:ilvl w:val=\"0\"/><w:numId w:val=\"1\"/></w:numPr>")
    if page_break:
        props.append("<w:pageBreakBefore/>")
    props_xml = "".join(props)
    runs = ""
    if text:
        runs += _run(text, size_half_pt=size_half_pt, bold=bold)
    if page_break and not text:
        runs = "<w:r><w:br w:type=\"page\"/></w:r>"
    return f"<w:p><w:pPr>{props_xml}</w:pPr>{runs}{extra_children}</w:p>"


def _page_break_paragraph() -> str:
    return "<w:p><w:r><w:br w:type=\"page\"/></w:r></w:p>"


def _table() -> str:
    columns = (3000, 2600, 2400)  # twips -> wider than the content box on purpose
    grid = "".join(f'<w:gridCol w:w="{value}"/>' for value in columns)

    def cell(text: str, *, header: bool = False) -> str:
        shade = '<w:shd w:val="clear" w:color="auto" w:fill="FFFFFF"/>' if header else ""
        return (
            "<w:tc><w:tcPr>"
            f'<w:tcW w:w="3000" w:type="dxa"/>{shade}'
            "</w:tcPr>"
            f"{_paragraph(text, size_half_pt=22 if not header else 20, bold=header)}"
            "</w:tc>"
        )

    def row(values: Tuple[str, str, str], header: bool = False) -> str:
        return "<w:tr>" + "".join(cell(value, header=header) for value in values) + "</w:tr>"

    return (
        "<w:tbl><w:tblPr>"
        '<w:tblW w:w="8000" w:type="dxa"/>'
        '<w:tblBorders><w:top w:val="single" w:sz="6"/><w:left w:val="single" w:sz="6"/>'
        '<w:bottom w:val="single" w:sz="6"/><w:right w:val="single" w:sz="6"/>'
        '<w:insideH w:val="single" w:sz="6"/><w:insideV w:val="single" w:sz="6"/>'
        "</w:tblBorders></w:tblPr>"
        f"<w:tblGrid>{grid}</w:tblGrid>"
        + row(TABLE_HEAD, header=True)
        + row(TABLE_ROW1)
        + row(TABLE_ROW2)
        + "</w:tbl>"
    )


def _inline_image(rid: str = "rId101", width_pt: float = 190.0, height_pt: float = 95.0) -> str:
    cx = int(width_pt * EMU_PER_PT)
    cy = int(height_pt * EMU_PER_PT)
    return (
        "<w:r><w:drawing>"
        f'<wp:inline distT="0" distB="0" distL="0" distR="0">'
        f'<wp:extent cx="{cx}" cy="{cy}"/>'
        '<wp:docPr id="7" name="lineart"/>'
        "<a:graphic><a:graphicData uri=\"http://schemas.openxmlformats.org/drawingml/2006/picture\">"
        "<pic:pic xmlns:pic=\"http://schemas.openxmlformats.org/drawingml/2006/picture\">"
        "<pic:nvPicPr><pic:cNvPr id=\"7\" name=\"img1\"/><pic:cNvPicPr/></pic:nvPicPr>"
        f'<pic:blipFill><a:blip r:embed="{rid}"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>'
        "<pic:spPr><a:xfrm><a:off x=\"0\" y=\"0\"/><a:ext cx=\""
        + str(cx)
        + "\" cy=\""
        + str(cy)
        + "\"/></a:xfrm></pic:spPr>"
        "</pic:pic>"
        "</a:graphicData></a:graphic>"
        "</wp:inline></w:drawing></w:r>"
    )


def _vml_image(rid: str = "rId102") -> str:
    return (
        "<w:r><w:pict>"
        '<v:shape id="Legacy" type="#_x0000_t75" style="width:120pt;height:60pt">'
        f'<v:imagedata r:id="{rid}" />'
        "</v:shape>"
        "</w:pict></w:r>"
    )


def _styles_xml() -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:styles xmlns:w="{W_NS}">'
        "<w:docDefaults><w:rPrDefault><w:rPr>"
        '<w:sz w:val="22"/><w:szCs w:val="22"/><w:rFonts w:ascii="Calibri" w:eastAsia="宋体"/>'
        "</w:rPr></w:rPrDefault></w:docDefaults>"
        '<w:style w:type="paragraph" w:default="1" w:styleId="Normal">'
        '<w:name w:val="Normal"/></w:style>'
        '<w:style w:type="paragraph" w:styleId="Title"><w:name w:val="Title"/>'
        '<w:rPr><w:b/><w:sz w:val="40"/></w:rPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/>'
        '<w:rPr><w:b/><w:sz w:val="32"/></w:rPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="Heading2"><w:name w:val="heading 2"/>'
        '<w:rPr><w:b/><w:sz w:val="28"/></w:rPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="Heading3"><w:name w:val="heading 3"/>'
        '<w:rPr><w:b/><w:sz w:val="25"/></w:rPr></w:style>'
        "</w:styles>"
    )


def _document_xml(*, second_image: bool = False, include_sect: bool = True) -> str:
    sect = (
        "<w:sectPr>"
        f'<w:pgSz w:w="{PAGE_W_TWIPS}" w:h="{PAGE_H_TWIPS}"/>'
        f'<w:pgMar w:top="{MARGIN_TWIPS}" w:right="{MARGIN_TWIPS}" '
        f'w:bottom="{MARGIN_TWIPS}" w:left="{MARGIN_TWIPS}" '
        'w:header="708" w:footer="708" w:gutter="0"/>'
        "</w:sectPr>"
    )
    if not include_sect:
        sect = ""
    paragraphs = [
        _paragraph(TITLE_TEXT, style="Title", align="center"),
        _paragraph("一、实验目的", style="Heading1"),
        _paragraph(BODY_TEXT),
        _paragraph("Objective and scope of the robotics measurement run.", style="Normal"),
        _paragraph("二、实测数据", style="Heading2"),
        _paragraph("重复定位精度 0.05 mm", numbered=True),
        _paragraph("额定负载 3 kg", numbered=True),
        _paragraph("节拍 12 s / cycle", numbered=True),
        _display_math_paragraph(),
        _paragraph(
            "其中inline ",
            extra_children=_inline_math() + _run(" 为内联公式。"),
        ),
        _paragraph("", extra_children=_inline_image()),
        _table(),
        _page_break_paragraph(),
        _paragraph("三、结论", style="Heading1"),
        _paragraph(PAGE2_TEXT),
        _paragraph("J1 = 15°，J2 = -30°，重复性 OK。"),
    ]
    if second_image:  # exercise the VML / r:id code path too
        paragraphs.insert(2, _paragraph("", extra_children=_vml_image()))
    body = "".join(paragraphs)
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{W_NS}" xmlns:r="{R_NS}" xmlns:m="{M_NS}" '
        f'xmlns:wp="{WP_NS}" xmlns:a="{A_NS}" xmlns:v="{V_NS}">'
        f"<w:body>{body}{sect}</w:body>"
        "</w:document>"
    )


def _display_math_paragraph() -> str:
    return f"<w:p><w:pPr><w:jc w:val=\"center\"/></w:pPr>{_display_math()}</w:p>"


def build_docx(
    path: Path,
    *,
    media: Optional[Dict[str, bytes]] = None,
    rels: Optional[str] = None,
    document: Optional[str] = None,
    styles: Optional[str] = None,
) -> Path:
    """Write a minimal-but-valid ``.docx`` package to ``path``."""

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    image_parts = media or {"word/media/img1.png": _lineart_png()}
    if rels is None:
        rel_items = "".join(
            f'<Relationship Id="rId101" Type="{R_NS}/image" '
            f'Target="media/img1.png"/>'
            for name in image_parts
            if name.endswith("img1.png")
        )
        rels = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'{rel_items}'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            "</Relationships>"
        )
    extensions = sorted({name.rsplit(".", 1)[-1] for name in image_parts})
    overrides = "".join(
        f'<Override PartName="/{name}" ContentType="{"image/png" if name.endswith(".png") else "application/octet-stream"}"/>'
        for name in image_parts
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        + "".join(
            f'<Default Extension="{ext}" ContentType="{"image/png" if ext == "png" else "application/octet-stream"}"/>'
            for ext in extensions
        )
        + '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        + '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
        + overrides
        + "</Types>"
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        "</Relationships>"
    )
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("_rels/.rels", root_rels)
        archive.writestr("word/document.xml", document or _document_xml())
        archive.writestr("word/styles.xml", styles or _styles_xml())
        archive.writestr("word/_rels/document.xml.rels", rels)
        for name, payload in image_parts.items():
            archive.writestr(name, payload)
    return path


@pytest.fixture(scope="module")
def sample_docx(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return build_docx(tmp_path_factory.mktemp("docx_fixture") / "report.docx")


@pytest.fixture(autouse=True)
def _pin_builtin_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force the pure-Python backend so no Word / WPS / LibreOffice is launched."""

    import src.docx_converter as converter

    monkeypatch.setenv("HYBRID_DOCX_BACKEND", "builtin")
    converter.reset_docx_backend_cache()
    yield
    converter.reset_docx_backend_cache()


# ---------------------------------------------------------------------------
# 0) Helpers / discovery
# ---------------------------------------------------------------------------
def test_extension_helpers() -> None:
    assert SUPPORTED_DOC_EXTENSIONS == (".pdf", ".docx")
    assert is_docx_path(Path("a/b/报告.DOCX"))
    assert is_docx_path("plain.docx")
    assert not is_docx_path("plain.pdf")
    assert not is_docx_path("legacy.doc")
    assert is_supported_doc_path("x.pdf") and is_supported_doc_path("x.docx")
    assert not is_supported_doc_path("x.txt")
    assert docx_backend_available("builtin") and docx_backend_available("auto")
    assert set(DOC_BACKENDS) == {"auto", "libreoffice", "office_com", "builtin"}


# ---------------------------------------------------------------------------
# 1) The built-in OOXML -> PDF renderer
# ---------------------------------------------------------------------------
def _compact(text: str) -> str:
    """Strip every whitespace run: PDF text extraction may add its own."""

    return "".join(text.split())


def test_builtin_backend_renders_two_pages(sample_docx: Path, tmp_path: Path) -> None:
    import fitz

    out = tmp_path / "report.pdf"
    info = convert_docx_to_pdf(sample_docx, out, backend="builtin")
    assert out.is_file() and out.stat().st_size > 1000
    assert info["backend"] == "builtin"
    assert Path(info["pdf_path"]) == out
    assert info["page_count"] == 2
    assert info["tables"] >= 1 and info["images"] >= 1
    assert info["paragraphs"] >= 10

    doc = fitz.open(str(out))
    try:
        assert len(doc) == 2
        first = doc[0]
        assert first.rect.width == pytest.approx(595.28, abs=1.0)
        assert first.rect.height == pytest.approx(841.89, abs=1.0)
        raw = first.get_text()
        text = _compact(raw)
        assert _compact(TITLE_TEXT) in text
        assert _compact(BODY_TEXT) in text
        for token in TABLE_HEAD + TABLE_ROW1:
            assert _compact(token) in text
        assert MATH_FRACTION in text and MATH_SUPER in text
        assert "•" in raw  # numbered paragraphs get a bullet prefix
        second_text = _compact(doc[1].get_text())
        assert _compact(PAGE2_TEXT) in second_text
        assert _compact(TITLE_TEXT) not in second_text

        # Table borders really are vector drawings, not text.
        assert len(first.get_drawings()) >= 9
        assert len(first.get_image_info()) >= 1
    finally:
        doc.close()


def test_builtin_backend_subsets_cjk_font(sample_docx: Path, tmp_path: Path) -> None:
    """The embedded CJK face must be subset, not dumped whole (~20 MB trap)."""

    out = tmp_path / "small.pdf"
    convert_docx_to_pdf(sample_docx, out, backend="builtin")
    assert out.stat().st_size < 2 * 1024 * 1024, (
        f"generated PDF is {out.stat().st_size} bytes: font subsetting regressed"
    )


def test_builtin_backend_preserves_section_geometry(tmp_path: Path) -> None:
    """``w:pgSz`` / ``w:pgMar`` drive the page box (here US Letter-ish)."""

    import fitz

    document = _document_xml().replace(
        f'w:w="{PAGE_W_TWIPS}" w:h="{PAGE_H_TWIPS}"',
        'w:w="12240" w:h="15840"',
    )
    path = build_docx(tmp_path / "letter.docx", document=document)
    out = tmp_path / "letter.pdf"
    info = convert_docx_to_pdf(path, out, backend="builtin")
    assert info["page_count"] >= 1
    doc = fitz.open(str(out))
    try:
        assert doc[0].rect.width == pytest.approx(12240 / 20.0, abs=1.0)
        assert doc[0].rect.height == pytest.approx(15840 / 20.0, abs=1.0)
    finally:
        doc.close()


def test_default_a4_geometry_when_sectpr_missing(tmp_path: Path) -> None:
    import fitz

    document = _document_xml(include_sect=False)
    path = build_docx(tmp_path / "nosect.docx", document=document)
    out = tmp_path / "nosect.pdf"
    info = convert_docx_to_pdf(path, out, backend="builtin")
    assert info["page_count"] >= 1
    doc = fitz.open(str(out))
    try:
        assert doc[0].rect.width == pytest.approx(595.28, abs=1.0)
        assert doc[0].rect.height == pytest.approx(841.89, abs=1.0)
    finally:
        doc.close()


def test_vml_and_rid_image_paths(tmp_path: Path) -> None:
    import fitz

    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId101" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/img1.png"/>'
        '<Relationship Id="rId102" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/img1.png"/>'
        "</Relationships>"
    )
    path = build_docx(
        tmp_path / "vml.docx",
        document=_document_xml(second_image=True),
        rels=rels,
    )
    out = tmp_path / "vml.pdf"
    info = convert_docx_to_pdf(path, out, backend="builtin")
    assert info["images"] >= 2
    doc = fitz.open(str(out))
    try:
        total = len(doc[0].get_image_info()) + len(doc[1].get_image_info())
        assert total >= 2
    finally:
        doc.close()


def test_missing_relationship_is_tolerated(tmp_path: Path) -> None:
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>'
    )
    path = build_docx(tmp_path / "norels.docx", rels=rels)
    out = tmp_path / "norels.pdf"
    info = convert_docx_to_pdf(path, out, backend="builtin")
    assert info["images"] == 0
    assert any("图片" in note or "关系" in note for note in info["warnings"])


# ---------------------------------------------------------------------------
# 2) Invalid input
# ---------------------------------------------------------------------------
def test_corrupt_docx_raises_value_error(tmp_path: Path) -> None:
    bogus = tmp_path / "broken.docx"
    bogus.write_bytes(b"PK\x03\x04 this is not a zip archive at all")
    with pytest.raises(ValueError) as excinfo:
        convert_docx_to_pdf(bogus, tmp_path / "broken.pdf", backend="builtin")
    assert "无法解析 DOCX 文件" in str(excinfo.value)

    # A valid ZIP without word/document.xml is rejected as well.
    not_docx = tmp_path / "other.docx"
    with zipfile.ZipFile(not_docx, "w") as archive:
        archive.writestr("hello.txt", "not a word document")
    with pytest.raises(ValueError) as excinfo:
        convert_docx_to_pdf(not_docx, tmp_path / "other.pdf")
    assert "DOCX" in str(excinfo.value)

    missing = tmp_path / "ghost.docx"
    with pytest.raises(FileNotFoundError):
        convert_docx_to_pdf(missing, tmp_path / "ghost.pdf")

    with pytest.raises(ValueError):
        convert_docx_to_pdf(bogus, tmp_path / "x.pdf", backend="no-such-backend")


def test_auto_backend_falls_back_to_builtin(
    sample_docx: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``auto`` walks libreoffice -> office_com -> builtin without hanging."""

    import src.docx_converter as converter

    monkeypatch.delenv("HYBRID_DOCX_BACKEND", raising=False)
    monkeypatch.setattr(converter, "_find_libreoffice", lambda: None)
    monkeypatch.setattr(converter, "_office_progid_candidates", lambda: [])
    out = tmp_path / "auto.pdf"
    info = convert_docx_to_pdf(sample_docx, out, backend="auto", timeout_sec=5.0)
    assert info["backend"] == "builtin"
    assert info["page_count"] == 2
    notes = " ".join(info.get("fallback_notes", []))
    assert "libreoffice" in notes and "office_com" in notes


def test_explicit_unavailable_backend_raises(
    sample_docx: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import src.docx_converter as converter

    monkeypatch.delenv("HYBRID_DOCX_BACKEND", raising=False)
    monkeypatch.setattr(converter, "_find_libreoffice", lambda: None)
    with pytest.raises(RuntimeError) as excinfo:
        convert_docx_to_pdf(sample_docx, tmp_path / "lo.pdf", backend="libreoffice")
    assert "libreoffice" in str(excinfo.value)
    assert not (tmp_path / "lo.pdf").exists()


# ---------------------------------------------------------------------------
# 3) Pipeline integration
# ---------------------------------------------------------------------------
def test_convert_pdf_accepts_docx_end_to_end(sample_docx: Path, tmp_path: Path) -> None:
    out_dir = tmp_path / "pipeline"
    results = convert_pdf(
        sample_docx,
        out_dir,
        load_pipeline_config(),
        load_machine_profile(),
    )
    assert len(results) == 2
    for index, result in enumerate(results, start=1):
        stem = f"page_{index:02d}"
        for suffix in (".svg", ".gcode", "_stats.json"):
            candidate = out_dir / f"{stem}{suffix}"
            assert candidate.is_file(), f"missing {candidate}"
            assert candidate.stat().st_size > 0
        assert result.page_number == index
        assert result.stats["source_docx"] == str(sample_docx)
        assert result.stats["docx_backend"] in DOC_BACKENDS
        counts = result.layers.counts()
        assert counts["text"] > 0, f"page {index} has no text layer"
        assert result.svg_path and result.gcode_path and result.layers_path
    first_counts = results[0].layers.counts()
    assert first_counts["vector"] > 0, "table borders must land in the vector layer"
    assert first_counts["image"] > 0, "embedded PNG must land in the image layer"

    stats_file = Path(results[0].stats_path)
    payload = json.loads(stats_file.read_text(encoding="utf-8"))
    assert payload["source_docx"] == str(sample_docx)


def test_convert_pdf_docx_progress_and_pages(sample_docx: Path, tmp_path: Path) -> None:
    events: List[Dict[str, Any]] = []
    results = convert_pdf(
        sample_docx,
        tmp_path / "prog",
        load_pipeline_config(),
        load_machine_profile(),
        pages=[2],
        progress_callback=events.append,
    )
    assert len(results) == 1
    assert results[0].page_number == 2
    messages = [str(event.get("message", "")) for event in events]
    assert any("DOCX" in message for message in messages), messages
    percents = [float(event["percent"]) for event in events]
    assert percents == sorted(percents)
    assert percents[0] == pytest.approx(0.0)
    assert percents[-1] == pytest.approx(100.0)


def test_office_com_script_template_formats() -> None:
    """Regression guard: the PowerShell template must survive ``str.format``.

    An unescaped ``{`` / ``}`` in the COM script silently turned every
    ``office_com`` attempt into ``KeyError`` instead of a real conversion.
    """

    import src.docx_converter as converter

    script = converter._PS_DOCX_TO_PDF.format(
        src="C:\\tmp\\a b.docx",
        dst="C:\\tmp\\a b.pdf",
        progids="'Word.Application', 'KWPS.Application'",
    )
    assert "$app.Documents.Open($src)" in script
    assert "ExportAsFixedFormat($dst, 17)" in script
    assert "DOCXPDF-OK" in script
    # The COM object is always released, even when the export throws.
    assert "finally" in script and "ReleaseComObject" in script
    assert "$app.Quit()" in script


def test_office_com_refuses_fast_without_office(
    tmp_path: Path, sample_docx: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No Word/WPS installed => the COM backend must bail out immediately."""

    import src.docx_converter as converter

    monkeypatch.delenv("HYBRID_DOCX_BACKEND", raising=False)
    converter.reset_docx_backend_cache()
    monkeypatch.setattr(converter, "_office_progid_candidates", lambda: [])
    started = time.monotonic()
    with pytest.raises(RuntimeError) as excinfo:
        convert_docx_to_pdf(sample_docx, tmp_path / "nocom.pdf", backend="office_com")
    assert time.monotonic() - started < 5.0
    assert "未检测到" in str(excinfo.value) or "不可用" in str(excinfo.value)
    assert not (tmp_path / "nocom.pdf").exists()


def test_unavailable_backend_is_cached(tmp_path: Path, sample_docx: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A backend that already failed is skipped (fast) on the next auto run."""

    import src.docx_converter as converter

    monkeypatch.delenv("HYBRID_DOCX_BACKEND", raising=False)
    converter.reset_docx_backend_cache()
    monkeypatch.setattr(converter, "_find_libreoffice", lambda: None)
    monkeypatch.setattr(converter, "_office_progid_candidates", lambda: [])
    first = convert_docx_to_pdf(sample_docx, tmp_path / "c1.pdf", backend="auto")
    second = convert_docx_to_pdf(sample_docx, tmp_path / "c2.pdf", backend="auto")
    assert first["backend"] == second["backend"] == "builtin"
    assert any("已跳过" in note for note in second["fallback_notes"]), second["fallback_notes"]
    assert not any("已跳过" in note for note in first.get("fallback_notes", []))


def test_convert_pdf_still_handles_plain_pdf(tmp_path: Path) -> None:
    demo = PROJECT_ROOT / "samples" / "demo_mixed_report.pdf"
    results = convert_pdf(
        demo,
        tmp_path / "pdf_only",
        load_pipeline_config(),
        load_machine_profile(),
        pages=[1],
    )
    assert len(results) == 1
    assert "source_docx" not in results[0].stats


# ---------------------------------------------------------------------------
# 3b) CLI
# ---------------------------------------------------------------------------
def test_cli_convert_accepts_docx(sample_docx: Path, tmp_path: Path) -> None:
    import subprocess

    out_dir = tmp_path / "cli_docx"
    proc = subprocess.run(
        [
            sys.executable,
            "cli.py",
            "convert",
            str(sample_docx),
            "--pages",
            "1",
            "--no-preview",
            "--out",
            str(out_dir),
        ],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=900,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "DOCX" in proc.stdout, proc.stdout
    assert "page_01: svg=" in proc.stdout
    assert (out_dir / "page_01.gcode").is_file()
    assert (out_dir / "_source_from_docx.pdf").is_file()


def test_cli_rejects_unsupported_extension(tmp_path: Path) -> None:
    import subprocess

    bogus = tmp_path / "notes.txt"
    bogus.write_text("hello", encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "cli.py", "convert", str(bogus), "--out", str(tmp_path / "o")],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )
    assert proc.returncode != 0
    assert "不支持的输入格式" in (proc.stdout + proc.stderr)


# ---------------------------------------------------------------------------
# 4) Web API
# ---------------------------------------------------------------------------
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
FORM = {
    "font": "",
    "pages": "",
    "remove_dashed": "true",
    "remove_light": "true",
    "remove_footer": "true",
    "remove_placeholders": "false",
    "jitter": "0.35",
    "char_spacing": "1.15",
    "cjk_min_advance": "0.85",
    "z_up": "0.0",
    "z_down": "2.0",
    "z_speed": "3000",
    "feed_rate": "1500",
    "dwell_down_sec": "0.15",
}


def _upload(name: str, payload: bytes) -> Dict[str, Tuple[str, bytes, str]]:
    mime = DOCX_MIME if name.lower().endswith(".docx") else "application/octet-stream"
    return {"pdf": (name, io.BytesIO(payload), mime)}


def _wait_for_task(client: Any, task_id: str, timeout: float = 240.0) -> Dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        response = client.get(f"/api/convert_status/{task_id}")
        assert response.status_code == 200, response.text
        payload = response.json()
        if payload["status"] in {"done", "error"}:
            return payload
        time.sleep(0.2)
    pytest.fail("async DOCX conversion did not finish in time")  # pragma: no cover


def test_web_convert_docx_sync_and_elements(sample_docx: Path, _pin_builtin_backend: None) -> None:
    from fastapi.testclient import TestClient

    from src.web_app import app

    payload = sample_docx.read_bytes()
    with TestClient(app) as client:
        response = client.post("/api/convert", files=_upload("report.docx", payload), data=FORM)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["ok"] is True
        assert result["source_pdf"] == "report.docx"
        assert len(result["pages"]) == 2
        assert result["total_pages"] == 2
        job = result["job"]
        for page in result["pages"]:
            for view in ("paper", "overlay", "toolpath"):
                image = client.get(page["files"][view])
                assert image.status_code == 200, (view, page["files"][view])
                assert image.headers["content-type"].startswith("image/png")
                assert len(image.content) > 1000

        elements = client.get(f"/api/job/{job}/elements", params={"page": 1})
        assert elements.status_code == 200, elements.text
        body = elements.json()
        assert body.get("ok") is True
        kinds = {item["kind"] for item in body["elements"]}
        assert {"text", "vector"} <= kinds or len(body["elements"]) > 0
        assert any(item["kind"] == "text" for item in body["elements"])

        job_info = client.get(f"/api/job/{job}/pages_status")
        assert job_info.status_code == 200, job_info.text

        # The job must be registered as a normal PDF job so every PDF-only
        # feature (element editing, lazy pages, overlay, streaming) applies.
        from src.web_app import _JOB_REGISTRY

        entry = _JOB_REGISTRY[job]
        assert entry["kind"] == "pdf"
        assert entry["pdf_path"].endswith("input.pdf")
        assert Path(entry["pdf_path"]).is_file()


def test_web_convert_docx_async_lazy_pages(sample_docx: Path, _pin_builtin_backend: None) -> None:
    from fastapi.testclient import TestClient

    from src.web_app import app

    payload = sample_docx.read_bytes()
    with TestClient(app) as client:
        data = dict(FORM)
        data["lazy_pages"] = "true"
        response = client.post("/api/convert_async", files=_upload("lazy.docx", payload), data=data)
        assert response.status_code == 200, response.text
        queued = response.json()
        assert queued["status"] == "queued"
        task_id = queued["task_id"]
        job_id = queued["job_id"]

        first: Optional[Dict[str, Any]] = None
        deadline = time.monotonic() + 180.0
        stages: List[str] = []
        while time.monotonic() < deadline:
            status = client.get(f"/api/convert_status/{task_id}").json()
            stages.append(str(status.get("stage")))
            if first is None and int(status.get("current_page", 0)) >= 1 and status.get("status") == "running":
                first = status
            if status["status"] in {"done", "error"}:
                break
            time.sleep(0.15)
        assert status["status"] == "done", status.get("error")
        assert status["percent"] == pytest.approx(100.0, abs=1e-6)
        assert "docx_convert" in stages, stages
        result = status["result"]
        assert result["lazy_pages"] is True
        assert result["source_pdf"] == "lazy.docx"
        assert result["total_pages"] == 2
        pages = result["pages"]
        assert pages[0]["ready"] is True or pages[0]["status"] == "ready"
        assert pages[1]["ready"] is False or pages[1]["status"] == "pending"
        if first is not None:  # pragma: no cover - timing dependent
            assert first["stage"].startswith("page_") or first["stage"] in {
                "init",
                "preview",
                "docx_convert",
            }, first["stage"]

        ensured = client.post(f"/api/job/{job_id}/ensure_page/2")
        assert ensured.status_code == 200, ensured.text
        ensured_body = ensured.json()
        assert ensured_body.get("ok") is True, ensured_body
        page2 = ensured_body["page"]
        assert page2["ready"] is True
        for view in ("paper", "overlay"):
            image = client.get(page2["files"][view])
            assert image.status_code == 200
            assert image.headers["content-type"].startswith("image/png")


def test_web_rejects_bad_uploads(tmp_path: Path, sample_docx: Path, _pin_builtin_backend: None) -> None:
    from fastapi.testclient import TestClient

    from src.web_app import app

    doc_bytes = b"\xd0\xcf\x11\xe0 legacy binary word 97-2003 payload"
    corrupt = build_corrupt_docx(tmp_path)
    with TestClient(app) as client:
        doc_response = client.post("/api/convert", files=_upload("legacy.doc", doc_bytes), data=FORM)
        assert doc_response.status_code == 400
        assert "旧版 .doc" in doc_response.json()["detail"]

        txt_response = client.post("/api/convert", files=_upload("notes.txt", b"hello"), data=FORM)
        assert txt_response.status_code == 400
        assert txt_response.json()["detail"] == "仅支持 .pdf 或 .docx 文件"

        bad = client.post("/api/convert", files=_upload("broken.docx", corrupt), data=FORM)
        assert bad.status_code == 400
        assert "无法解析 DOCX 文件" in bad.json()["detail"]

        async_bad = client.post(
            "/api/convert_async",
            files=_upload("legacy2.doc", doc_bytes),
            data=FORM,
        )
        assert async_bad.status_code == 400

        async_corrupt = client.post(
            "/api/convert_async",
            files=_upload("broken.docx", corrupt),
            data=FORM,
        )
        assert async_corrupt.status_code == 200, async_corrupt.text
        payload = _wait_for_task(client, async_corrupt.json()["task_id"])
        assert payload["status"] == "error"
        assert "无法解析 DOCX 文件" in payload["message"]

        empty = client.post("/api/convert", files=_upload("empty.docx", b""), data=FORM)
        assert empty.status_code == 400


def test_pdf_upload_still_works_and_labels(_pin_builtin_backend: None) -> None:
    from fastapi.testclient import TestClient

    from src.web_app import app

    demo = PROJECT_ROOT / "samples" / "demo_mixed_report.pdf"
    with TestClient(app) as client:
        response = client.post(
            "/api/convert",
            files=_upload("demo_mixed_report.pdf", demo.read_bytes()),
            data={**FORM, "pages": "1"},
        )
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["source_pdf"] == "demo_mixed_report.pdf"
        assert len(result["pages"]) == 1


def test_frontend_marks_docx_support() -> None:
    """The workbench HTML must advertise (and accept) ``.docx`` files."""

    source = (PROJECT_ROOT / "src" / "web_app.py").read_text(encoding="utf-8")
    assert 'id="pdfFile"' in source
    assert "application/vnd.openxmlformats-officedocument.wordprocessingml.document" in source
    assert ".docx" in source
    assert "PDF / DOCX" in source
    for dom_id in ("pdfFile", "fileLabel", "drop", "useSample", "generate", "tbImport"):
        assert dom_id in source, f"DOM id {dom_id} must stay intact"


def build_corrupt_docx(tmp_path: Path) -> bytes:
    path = tmp_path / "corrupt.docx"
    path.write_bytes(b"this is definitely not a zip container")
    return path.read_bytes()
