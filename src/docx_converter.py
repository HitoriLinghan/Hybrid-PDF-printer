"""``.docx`` -> ``.pdf`` conversion for the hybrid PDF plotter.

The plotter pipeline (``src.pdf_pipeline``) only speaks PDF.  This module adds
first-class Word support by turning a ``.docx`` into a normal, paginated PDF
*before* the pipeline ever sees it, so every downstream feature (text spans,
formula detection, vector / image layers, SVG, G-code, previews, element
editing) works unchanged.

Three backends are available, tried in order by ``backend="auto"``:

``libreoffice``
    ``soffice --headless --convert-to pdf`` when LibreOffice is installed.
``office_com``
    Windows only: drive Microsoft Word (``Word.Application``) or WPS Office
    (``KWPS.Application``) through PowerShell COM and ``ExportAsFixedFormat``.
``builtin``
    A dependency-free OOXML renderer: the ``.docx`` ZIP is unpacked with
    ``zipfile``, ``word/document.xml`` / ``word/styles.xml`` /
    ``word/_rels/document.xml.rels`` are parsed with
    :mod:`xml.etree.ElementTree` and the flow (paragraphs, tables, inline
    images, OMML maths) is laid out onto A4 pages with PyMuPDF.  This backend
    always works, which makes it the guaranteed floor of the strategy.

Only the standard library plus ``fitz`` (already required by the pipeline) is
used -- no extra package is ever needed.
"""

from __future__ import annotations

import io
import os
import posixpath
import re
import shutil
import subprocess
import tempfile
import time
import zipfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union

import fitz

__all__ = [
    "SUPPORTED_DOC_EXTENSIONS",
    "DOC_BACKENDS",
    "is_docx_path",
    "is_supported_doc_path",
    "docx_backend_available",
    "convert_docx_to_pdf",
]

#: Input extensions the plotter accepts out of the box.
SUPPORTED_DOC_EXTENSIONS = (".pdf", ".docx")

#: Valid ``backend`` values of :func:`convert_docx_to_pdf`.
DOC_BACKENDS = ("auto", "libreoffice", "office_com", "builtin")

# ---------------------------------------------------------------------------
# XML namespaces / unit constants
# ---------------------------------------------------------------------------
W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
M_NS = "http://schemas.openxmlformats.org/officeDocument/2006/math"
A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
WP_NS = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
V_NS = "urn:schemas-microsoft-com:vml"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"

TWIPS_PER_PT = 20.0
EMU_PER_PT = 12700.0

A4_WIDTH_PT = 595.28
A4_HEIGHT_PT = 841.89
DEFAULT_MARGIN_PT = 56.7  # ~20 mm

#: Heading / title style names -> (font size pt, bold).  Used when the
#: document's own ``styles.xml`` does not declare an explicit size.
_HEADING_DEFAULTS: Dict[str, Tuple[float, bool]] = {
    "title": (20.0, True),
    "subtitle": (15.0, False),
    "heading1": (16.0, True),
    "heading2": (14.0, True),
    "heading3": (12.5, True),
    "heading4": (12.0, True),
    "heading5": (11.5, True),
    "heading6": (11.0, True),
    "heading7": (11.0, True),
    "heading8": (11.0, True),
    "heading9": (11.0, True),
}
_NORMAL_SIZE_PT = 11.0

#: Closing punctuation that should never start a line.
_NO_BREAK_BEFORE = set("，。、；：？！）］｝〉》」』】’”…％%℃")

_CJK_FONT_CANDIDATES = (
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\simsun.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    r"C:\Windows\Fonts\NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/opentype/source-han-sans/SourceHanSansSC-Regular.otf",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Supplemental/Songti.ttc",
)
_BOLD_FONT_CANDIDATES = (
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    r"C:\Windows\Fonts\NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/System/Library/Fonts/PingFang.ttc",
)

#: Image parts the builtin renderer can hand straight to PyMuPDF.
_INSERTABLE_IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".bmp", ".gif", ".tif", ".tiff")


def _w(tag: str) -> str:
    return f"{{{W_NS}}}{tag}"


def _m(tag: str) -> str:
    return f"{{{M_NS}}}{tag}"


def _wp(tag: str) -> str:
    return f"{{{WP_NS}}}{tag}"


def _r(tag: str) -> str:
    return f"{{{R_NS}}}{tag}"


def _localname(element: ET.Element) -> str:
    tag = str(element.tag)
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _attr(element: Optional[ET.Element], name: str, ns: str = W_NS) -> Optional[str]:
    """Read an attribute, tolerating documents that omit the namespace."""

    if element is None:
        return None
    value = element.get(f"{{{ns}}}{name}")
    if value is None:
        value = element.get(name)
    return value


def _attr_float(
    element: Optional[ET.Element],
    name: str,
    ns: str = W_NS,
    default: Optional[float] = None,
) -> Optional[float]:
    raw = _attr(element, name, ns)
    if raw is None:
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def _attr_int(
    element: Optional[ET.Element],
    name: str,
    ns: str = W_NS,
    default: Optional[int] = None,
) -> Optional[int]:
    value = _attr_float(element, name, ns, None)
    if value is None:
        return default
    return int(value)


def _flag_on(element: Optional[ET.Element]) -> bool:
    """``<w:b/>`` means *on*; ``<w:b w:val="0"|"false"|"none"/>`` means off."""

    if element is None:
        return False
    value = _attr(element, "val")
    if value is None:
        return True
    return str(value).strip().lower() not in ("0", "false", "off", "none", "no")


def _twips_to_pt(value: Optional[float]) -> Optional[float]:
    if value is None:
        return None
    return float(value) / TWIPS_PER_PT


# ---------------------------------------------------------------------------
# Public helpers
# ---------------------------------------------------------------------------
def is_docx_path(path: Union[str, Path]) -> bool:
    """True when ``path`` looks like an OOXML Word document."""

    try:
        return Path(str(path)).suffix.lower() == ".docx"
    except (TypeError, ValueError):  # pragma: no cover - defensive
        return False


def is_supported_doc_path(path: Union[str, Path]) -> bool:
    """True for every input the plotter accepts (``.pdf`` and ``.docx``)."""

    try:
        return Path(str(path)).suffix.lower() in SUPPORTED_DOC_EXTENSIONS
    except (TypeError, ValueError):  # pragma: no cover - defensive
        return False


# ---------------------------------------------------------------------------
# Package handling
# ---------------------------------------------------------------------------
class _BackendUnavailable(RuntimeError):
    """Raised internally when a backend cannot run on this machine."""


class _Package:
    """A validated ``.docx`` ZIP package with the parts the renderer needs."""

    def __init__(self, path: Path) -> None:
        self.path = path
        try:
            self.zip = zipfile.ZipFile(str(path))
        except (zipfile.BadZipFile, OSError) as exc:
            raise ValueError(
                f"无法解析 DOCX 文件：不是有效的 .docx 压缩文档（{path.name}）"
            ) from exc
        self.names = set(self.zip.namelist())
        if "word/document.xml" not in self.names:
            self.close()
            raise ValueError(
                f"无法解析 DOCX 文件：压缩包内缺少 word/document.xml（{path.name}）"
            )
        self.document = self.parse_xml("word/document.xml")
        if self.document is None:
            self.close()
            raise ValueError(
                f"无法解析 DOCX 文件：word/document.xml 不是合法的 XML（{path.name}）"
            )

    # -- low level ---------------------------------------------------------
    def read(self, part: str) -> Optional[bytes]:
        try:
            return self.zip.read(part)
        except (KeyError, OSError):
            return None

    def parse_xml(self, part: str) -> Optional[ET.Element]:
        raw = self.read(part)
        if raw is None:
            return None
        try:
            return ET.fromstring(raw)
        except ET.ParseError:
            return None

    def close(self) -> None:
        try:
            self.zip.close()
        except Exception:  # pragma: no cover - best effort
            pass

    # -- high level --------------------------------------------------------
    def body(self) -> Optional[ET.Element]:
        return self.document.find(_w("body"))

    def rels(self) -> Dict[str, str]:
        """``rId`` -> package part name, for ``word/document.xml``."""

        mapping: Dict[str, str] = {}
        root = self.parse_xml("word/_rels/document.xml.rels")
        if root is None:
            return mapping
        for rel in list(root):
            if _localname(rel) != "Relationship":
                continue
            rid = _attr(rel, "Id", REL_NS)
            target = _attr(rel, "Target", REL_NS)
            mode = (_attr(rel, "TargetMode", REL_NS) or "internal").strip().lower()
            if not rid or not target or mode == "external":
                continue
            if target.startswith("/"):
                part = posixpath.normpath(target.lstrip("/"))
            else:
                part = posixpath.normpath(posixpath.join("word", target))
            mapping[rid] = part.replace("\\", "/")
        return mapping


# ---------------------------------------------------------------------------
# Style table
# ---------------------------------------------------------------------------
@dataclass
class _StyleInfo:
    name: str = ""
    size_pt: Optional[float] = None
    bold: Optional[bool] = None
    italic: Optional[bool] = None
    based_on: str = ""
    is_heading: bool = False
    heading_size: Optional[float] = None


class _StyleMap:
    """Resolves ``w:pStyle`` ids into a concrete font size / bold choice."""

    def __init__(self, package: _Package) -> None:
        self.default_size = _NORMAL_SIZE_PT
        self.default_bold = False
        self.styles: Dict[str, _StyleInfo] = {}
        self._cache: Dict[str, Dict[str, Any]] = {}
        root = package.parse_xml("word/styles.xml")
        if root is None:
            return
        defaults = root.find(_w("docDefaults"))
        if defaults is not None:
            rpr = defaults.find(f"{_w('rPrDefault')}/{_w('rPr')}")
            if rpr is not None:
                sz = rpr.find(_w("sz"))
                half = _attr_float(sz, "val") if sz is not None else _attr_float(rpr, "sz")
                if half:
                    self.default_size = max(5.0, min(96.0, half / 2.0))
        for element in root.findall(_w("style")):
            sid = _attr(element, "styleId")
            if not sid:
                continue
            info = _StyleInfo()
            info.name = (_attr(element.find(_w("name")), "val") or "").strip()
            info.based_on = _attr(element.find(_w("basedOn")), "val") or ""
            rpr = element.find(_w("rPr"))
            if rpr is not None:
                sz = rpr.find(_w("sz"))
                if sz is not None:
                    half = _attr_float(sz, "val")
                    if half:
                        info.size_pt = max(5.0, min(96.0, half / 2.0))
                bold_el = rpr.find(_w("b"))
                if bold_el is not None:
                    info.bold = _flag_on(bold_el)
                italic_el = rpr.find(_w("i"))
                if italic_el is not None:
                    info.italic = _flag_on(italic_el)
            key = re.sub(r"[^a-z0-9]", "", info.name.lower())
            if key in _HEADING_DEFAULTS:
                info.is_heading = True
                info.heading_size = _HEADING_DEFAULTS[key][0]
            else:
                match = re.match(r"^(?:heading|标题|標題)([1-9])$", key)
                if match:
                    info.is_heading = True
                    info.heading_size = _HEADING_DEFAULTS[f"heading{match.group(1)}"][0]
            self.styles[sid] = info

    def resolve(self, style_id: Optional[str]) -> Dict[str, Any]:
        """Effective ``{"size", "bold", "italic", "heading"}`` for a style id."""

        if not style_id:
            return {
                "size": self.default_size,
                "bold": self.default_bold,
                "italic": False,
                "heading": False,
            }
        cached = self._cache.get(style_id)
        if cached is not None:
            return cached
        size: Optional[float] = None
        bold: Optional[bool] = None
        italic: Optional[bool] = None
        heading = False
        seen: set = set()
        current: Optional[str] = style_id
        depth = 0
        while current and current not in seen and depth < 8:
            seen.add(current)
            info = self.styles.get(current)
            if info is None:
                break
            if size is None and info.size_pt is not None:
                size = info.size_pt
            if bold is None and info.bold is not None:
                bold = info.bold
            if italic is None and info.italic is not None:
                italic = info.italic
            if info.is_heading:
                heading = True
                if size is None:
                    size = info.heading_size
                if bold is None:
                    bold = True
            current = info.based_on or None
            depth += 1
        resolved = {
            "size": size if size is not None else _NORMAL_SIZE_PT,
            "bold": bool(bold) if bold is not None else self.default_bold,
            "italic": bool(italic) if italic is not None else False,
            "heading": heading,
        }
        self._cache[style_id] = resolved
        return resolved


# ---------------------------------------------------------------------------
# OMML maths -> readable text
# ---------------------------------------------------------------------------
def _omml_children(element: ET.Element, tag: str) -> List[ET.Element]:
    return [child for child in element if _localname(child) == tag]


def _omml_join(parts: Iterable[str]) -> str:
    out: List[str] = []
    for part in parts:
        if not part:
            continue
        if out and (out[-1][-1].isspace() and part[0].isspace()):
            part = part.lstrip()
            if not part:
                continue
        out.append(part)
    return "".join(out)


def _omml_group(text: str) -> str:
    """Parenthesise a compound operand so ``a+b/c`` stays unambiguous."""

    text = (text or "").strip()
    if not text:
        return ""
    if len(text) == 1:
        return text
    if text.startswith("(") and text.endswith(")"):
        return text
    if not any(ch in text for ch in "+-*/=^_ "):
        return text
    return f"({text})"


def _omml_part(element: ET.Element, tag: str) -> str:
    return _omml_join(_omml_text(child) for child in _omml_children(element, tag))


def _omml_text(element: ET.Element) -> str:
    """Recursively flatten an OMML subtree into plain, readable text."""

    name = _localname(element)
    if name == "t":
        return element.text or ""
    if name.endswith("Pr") or name in ("ctrlPr", "ctrl", "deJc", "grow"):
        return ""

    if name == "f":  # fraction
        num = _omml_group(_omml_part(element, "num"))
        den = _omml_group(_omml_part(element, "den"))
        return f"{num}/{den}"
    if name == "sSup":
        return f"{_omml_group(_omml_part(element, 'e'))}^{_omml_group(_omml_part(element, 'sup'))}"
    if name == "sSub":
        return f"{_omml_group(_omml_part(element, 'e'))}_{_omml_group(_omml_part(element, 'sub'))}"
    if name == "sSubSup":
        return (
            f"{_omml_group(_omml_part(element, 'e'))}"
            f"_{_omml_group(_omml_part(element, 'sub'))}"
            f"^{_omml_group(_omml_part(element, 'sup'))}"
        )
    if name == "rad":  # radical
        body = _omml_group(_omml_part(element, "e"))
        degree = _omml_group(_omml_part(element, "deg"))
        if degree:
            return f"^{degree}√({body})"
        return f"√({body})"
    if name == "nary":  # ∫ / ∑ / ∏ …
        chr_el = element.find(f"{_w('naryPr')}/{_m('chr')}")
        if chr_el is None:
            chr_el = element.find(f"{_m('naryPr')}/{_m('chr')}")
        symbol = _attr(chr_el, "val", M_NS) if chr_el is not None else None
        symbol = symbol or "∫"
        low = _omml_group(_omml_part(element, "sub"))
        up = _omml_group(_omml_part(element, "sup"))
        body = _omml_group(_omml_part(element, "e"))
        rendered = symbol
        if low:
            rendered += f"_{low}"
        if up:
            rendered += f"^{up}"
        return f"{rendered}{body}"
    if name == "d":  # delimiter
        dpr = element.find(_m("dPr"))
        beg = "(" if dpr is None else (_attr(dpr.find(_m("begChr")), "val", M_NS) or "(")
        end = ")" if dpr is None else (_attr(dpr.find(_m("endChr")), "val", M_NS) or ")")
        sep = ", " if dpr is None else (_attr(dpr.find(_m("sepChr")), "val", M_NS) or ", ")
        inner = [_omml_text(child) for child in _omml_children(element, "e")]
        inner = [item for item in inner if item.strip()]
        return f"{beg}{sep.join(inner)}{end}"
    if name == "acc":
        return f"({_omml_part(element, 'e')})'"
    if name == "bar":
        return f"[{_omml_part(element, 'e')}]"
    if name == "func":
        return f"{_omml_part(element, 'fName')}({_omml_group(_omml_part(element, 'e'))})"
    if name in ("limLow", "limUpp"):
        glue = "_" if name == "limLow" else "^"
        return f"{_omml_group(_omml_part(element, 'e'))}{glue}{_omml_group(_omml_part(element, 'lim'))}"
    if name == "m":  # matrix
        rows = []
        for mr in _omml_children(element, "mr"):
            cells = [_omml_text(child) for child in mr if _localname(child) == "e"]
            rows.append(" ".join(cell.strip() for cell in cells if cell.strip()))
        return " | ".join(row for row in rows if row)
    if name == "eqArr":
        rows = [_omml_text(child).strip() for child in _omml_children(element, "e")]
        return " ; ".join(row for row in rows if row)

    # Default: concatenate children in document order (m:r, m:e, w:r …).
    return _omml_join(_omml_text(child) for child in element)


# ---------------------------------------------------------------------------
# Inline / block model
# ---------------------------------------------------------------------------
@dataclass
class _ImageRef:
    part: str
    data: bytes
    width_pt: float
    height_pt: float


@dataclass
class _Atom:
    """One unbreakable inline item of a paragraph."""

    kind: str  # text | space | tab | break | pagebreak | image
    text: str = ""
    size: float = _NORMAL_SIZE_PT
    bold: bool = False
    italic: bool = False
    image: Optional[_ImageRef] = None
    width: float = 0.0
    height: float = 0.0
    ascent: float = 0.0
    source: str = "text"  # "text" | "math"


@dataclass
class _Line:
    atoms: List[_Atom] = field(default_factory=list)
    width: float = 0.0
    height: float = 0.0
    ascent: float = 0.0
    page_break_after: bool = False


@dataclass
class _Paragraph:
    atoms: List[_Atom] = field(default_factory=list)
    align: str = "left"
    indent_left: float = 0.0
    indent_right: float = 0.0
    line_spacing: float = 1.2
    space_before: float = 0.0
    space_after: float = 0.0
    page_break_before: bool = False
    bullet: bool = False
    display_math: bool = False

    def plain_text(self) -> str:
        return "".join(
            atom.text for atom in self.atoms if atom.kind in ("text", "space", "tab")
        )


@dataclass
class _Section:
    """Flow items (``_Paragraph`` / table mapping) sharing one page geometry."""

    items: List[Any] = field(default_factory=list)
    geometry: "_Geometry" = field(default_factory=lambda: _Geometry.default())


class _BlockParser:
    """Turns ``word/document.xml`` into paragraphs, tables and page geometry."""

    def __init__(self, package: _Package) -> None:
        self.package = package
        self.styles = _StyleMap(package)
        self.rels = package.rels()
        self.counters = {"paragraphs": 0, "tables": 0, "images": 0, "math": 0}
        self.warnings: List[str] = []

    # -- images ------------------------------------------------------------
    def _natural_size(self, data: bytes) -> Tuple[float, float]:
        try:
            from PIL import Image

            with Image.open(io.BytesIO(data)) as handle:
                width, height = handle.size
            if width > 0 and height > 0:
                return float(width), float(height)
        except Exception:
            pass
        try:
            pix = fitz.Pixmap(stream=data)
            if pix.width > 0 and pix.height > 0:
                return float(pix.width), float(pix.height)
        except Exception:
            pass
        return 240.0, 180.0

    def _load_image(
        self,
        rid: Optional[str],
        extent: Optional[ET.Element],
        pt_size: Optional[Tuple[float, float]] = None,
    ) -> Optional[_ImageRef]:
        if not rid:
            return None
        part = self.rels.get(rid)
        if not part:
            self.warnings.append(f"缺少图片关系 {rid}")
            return None
        data = self.package.read(part)
        if not data:
            self.warnings.append(f"内嵌图片数据缺失：{part}")
            return None
        if not part.lower().endswith(_INSERTABLE_IMAGE_SUFFIXES):
            self.warnings.append(
                f"暂不支持内嵌图片格式：{posixpath.splitext(part)[1] or part}"
            )
            return None
        width = _attr_float(extent, "cx", WP_NS)
        height = _attr_float(extent, "cy", WP_NS)
        if width and height and width > 0 and height > 0:
            width_pt = max(4.0, width / EMU_PER_PT)
            height_pt = max(4.0, height / EMU_PER_PT)
        elif pt_size and pt_size[0] > 0 and pt_size[1] > 0:
            width_pt = max(4.0, pt_size[0])
            height_pt = max(4.0, pt_size[1])
        else:
            base_w, base_h = self._natural_size(data)
            width_pt = max(4.0, base_w * 0.5)  # 96 dpi pixels -> points
            height_pt = max(4.0, base_h * 0.5)
        self.counters["images"] += 1
        return _ImageRef(part=part, data=data, width_pt=width_pt, height_pt=height_pt)

    def _drawing_image(self, drawing: ET.Element) -> Optional[_ImageRef]:
        extent = drawing.find(_wp("extent"))
        if extent is None:
            for node in drawing.iter():
                if _localname(node) == "extent":
                    extent = node
                    break
        rid: Optional[str] = None
        for node in drawing.iter():
            if _localname(node) == "blip":
                rid = _attr(node, "embed", R_NS) or _attr(node, "link", R_NS)
                if rid:
                    break
        if not rid:
            for node in drawing.iter():
                if _localname(node) == "imagedata":
                    rid = _attr(node, "id", R_NS) or _attr(node, "embed", R_NS)
                    if rid:
                        break
        return self._load_image(rid, extent)

    def _pict_image(self, pict: ET.Element) -> Optional[_ImageRef]:
        rid: Optional[str] = None
        for node in pict.iter():
            if _localname(node) == "imagedata":
                rid = (
                    _attr(node, "id", R_NS)
                    or _attr(node, "embed", R_NS)
                    or _attr(node, "rid", R_NS)
                )
                if rid:
                    break
        return self._load_image(rid, None, pt_size=_vml_style_size(pict))

    # -- runs --------------------------------------------------------------
    def _run_atoms(
        self, run: ET.Element, size: float, bold: bool, italic: bool
    ) -> List[_Atom]:
        size, bold, italic = _style_from_rpr(run.find(_w("rPr")), size, bold, italic)
        atoms: List[_Atom] = []
        for child in run:
            name = _localname(child)
            if name == "t":
                if child.text:
                    atoms.extend(_split_text(child.text, size, bold, italic))
            elif name == "tab":
                atoms.append(_Atom(kind="tab", text="\t", size=size))
            elif name in ("cr", "br"):
                kind = _attr(child, "type") or ""
                if kind in ("page", "column", "margin"):
                    atoms.append(_Atom(kind="pagebreak"))
                else:
                    atoms.append(_Atom(kind="break"))
            elif name == "noBreakHyphen":
                atoms.extend(_split_text("-", size, bold, italic))
            elif name == "sym":
                font = (_attr(child, "font") or "").lower()
                if "wingdings" in font or "symbol" in font:
                    continue  # decorative symbol fonts are useless to the plotter
            elif name == "drawing":
                image = self._drawing_image(child)
                if image is not None:
                    atoms.append(_Atom(kind="image", image=image, size=size))
            elif name == "pict":
                image = self._pict_image(child)
                if image is not None:
                    atoms.append(_Atom(kind="image", image=image, size=size))
            elif name in ("oMath", "oMathPara"):
                atoms.extend(self._math_atoms(child, size, bold, italic))
        return atoms

    def _math_atoms(
        self, element: ET.Element, size: float, bold: bool, italic: bool
    ) -> List[_Atom]:
        if _localname(element) == "oMathPara":
            parts = [
                _omml_text(child).strip()
                for child in element
                if _localname(child) == "oMath"
            ]
            text = "   ".join(part for part in parts if part)
        else:
            text = _omml_text(element).strip()
        self.counters["math"] += 1
        if not text:
            return []
        return _split_text(text, max(size, 10.0), bold, italic, source="math")

    def _container_atoms(
        self, element: ET.Element, size: float, bold: bool, italic: bool
    ) -> List[_Atom]:
        """Atoms of a container, descending into links / revisions / content runs."""

        atoms: List[_Atom] = []
        for child in element:
            name = _localname(child)
            if name == "r":
                atoms.extend(self._run_atoms(child, size, bold, italic))
            elif name in ("oMath", "oMathPara"):
                atoms.extend(self._math_atoms(child, size, bold, italic))
            elif name in (
                "hyperlink",
                "ins",
                "smartTag",
                "fldSimple",
                "sdt",
                "sdtContent",
                "customXml",
                "bdo",
                "dir",
                "proofErr",
            ):
                atoms.extend(self._container_atoms(child, size, bold, italic))
        return atoms

    # -- paragraphs --------------------------------------------------------
    def paragraph(self, para: ET.Element) -> _Paragraph:
        self.counters["paragraphs"] += 1
        out = _Paragraph()
        ppr = para.find(_w("pPr"))
        style_id = _attr(ppr.find(_w("pStyle")), "val") if ppr is not None else None
        base = self.styles.resolve(style_id)
        size = float(base["size"])
        bold = bool(base["bold"])
        italic = bool(base["italic"])

        if ppr is not None:
            jc = _attr(ppr.find(_w("jc")), "val") or "left"
            jc = str(jc)
            if jc in ("both", "distribute"):
                out.align = "left"
            else:
                out.align = jc
            ind = ppr.find(_w("ind"))
            if ind is not None:
                left = _twips_to_pt(_attr_float(ind, "left")) or 0.0
                right = _twips_to_pt(_attr_float(ind, "right")) or 0.0
                first = _twips_to_pt(_attr_float(ind, "firstLine")) or 0.0
                hanging = _twips_to_pt(_attr_float(ind, "hanging")) or 0.0
                out.indent_left = max(0.0, left) + max(0.0, first)
                out.indent_right = max(0.0, right)
                if hanging:
                    out.indent_left = max(0.0, left) + hanging
            spacing = ppr.find(_w("spacing"))
            if spacing is not None:
                out.space_before = max(
                    0.0, _twips_to_pt(_attr_float(spacing, "before")) or 0.0
                )
                out.space_after = max(
                    0.0, _twips_to_pt(_attr_float(spacing, "after")) or 0.0
                )
                line = _attr_float(spacing, "line")
                rule = (_attr(spacing, "lineRule") or "auto").lower()
                if line and line > 0:
                    ratio = line / 240.0 if rule == "auto" else line / 12.0
                    out.line_spacing = max(0.7, min(3.0, ratio))
                else:
                    out.line_spacing = 1.2
            if ppr.find(_w("numPr")) is not None:
                out.bullet = True
                out.indent_left = max(out.indent_left, 14.0)
            if _flag_on(ppr.find(_w("pageBreakBefore"))):
                out.page_break_before = True
            size, bold, italic = _style_from_rpr(
                ppr.find(_w("rPr")), size, bold, italic
            )

        # ``w:pPr`` / ``w:rPr`` are property-only children and are ignored by the
        # walker; everything else (runs, hyperlinks, OMML, images, ...) is
        # collected in strict document order.
        atoms = self._container_atoms(para, size, bold, italic)
        has_math = any(
            atom.source == "math" and (atom.kind == "image" or atom.text.strip())
            for atom in atoms
        )
        has_other_content = any(
            atom.source != "math" and (atom.kind == "image" or atom.text.strip())
            for atom in atoms
        )
        if out.bullet:
            atoms.insert(
                0, _Atom(kind="text", text="• ", size=size, bold=bold, italic=italic)
            )
        out.atoms = atoms
        out.display_math = bool(has_math and not has_other_content)
        if out.display_math:
            out.align = "center"
        return out

    # -- tables ------------------------------------------------------------
    def table(self, tbl: ET.Element) -> Dict[str, Any]:
        self.counters["tables"] += 1
        grid = [
            _twips_to_pt(_attr_float(col, "w")) or 0.0
            for col in tbl.findall(f"{_w('tblGrid')}/{_w('gridCol')}")
        ]
        rows: List[Dict[str, Any]] = []
        for tr in tbl.findall(_w("tr")):
            trpr = tr.find(_w("trPr"))
            height_el = trpr.find(_w("trHeight")) if trpr is not None else None
            cells: List[Dict[str, Any]] = []
            column = 0
            for tc in tr.findall(_w("tc")):
                tcpr = tc.find(_w("tcPr"))
                span_el = tcpr.find(_w("gridSpan")) if tcpr is not None else None
                span = max(1, _attr_int(span_el, "val", default=1) or 1)
                vmerge_el = tcpr.find(_w("vMerge")) if tcpr is not None else None
                vmerge: Optional[str] = None
                if vmerge_el is not None:
                    vmerge = (_attr(vmerge_el, "val") or "continue").lower()
                    if vmerge not in ("restart", "continue"):
                        vmerge = "continue"
                paragraphs: List[_Paragraph] = []
                for child in tc:
                    name = _localname(child)
                    if name == "p":
                        paragraphs.append(self.paragraph(child))
                    elif name == "tbl":
                        self.warnings.append("嵌套表格按空单元格处理")
                cells.append(
                    {
                        "col": column,
                        "span": span,
                        "vmerge": vmerge,
                        "paragraphs": paragraphs or [_Paragraph()],
                    }
                )
                column += span
            if cells:
                rows.append({"cells": cells, "height": _twips_to_pt(_attr_float(height_el, "val")) or 0.0})
        return {"grid": grid, "rows": rows}

    # -- geometry ----------------------------------------------------------
    @staticmethod
    def geometry(section: Optional[ET.Element]) -> "_Geometry":
        if section is None:
            return _Geometry.default()
        pg_sz = section.find(_w("pgSz"))
        pg_mar = section.find(_w("pgMar"))
        width = _twips_to_pt(_attr_float(pg_sz, "w"))
        height = _twips_to_pt(_attr_float(pg_sz, "h"))
        left = _twips_to_pt(_attr_float(pg_mar, "left"))
        right = _twips_to_pt(_attr_float(pg_mar, "right"))
        top = _twips_to_pt(_attr_float(pg_mar, "top"))
        bottom = _twips_to_pt(_attr_float(pg_mar, "bottom"))
        gutter = _twips_to_pt(_attr_float(pg_mar, "gutter")) or 0.0
        return _Geometry(
            width=width if width and width > 50 else A4_WIDTH_PT,
            height=height if height and height > 50 else A4_HEIGHT_PT,
            left=left if left is not None else DEFAULT_MARGIN_PT,
            right=right if right is not None else DEFAULT_MARGIN_PT,
            top=top if top is not None else DEFAULT_MARGIN_PT,
            bottom=bottom if bottom is not None else DEFAULT_MARGIN_PT,
            gutter=max(0.0, gutter),
        )

    # -- document flow -----------------------------------------------------
    def sections(self) -> List["_Section"]:
        """Sections in document order, each carrying its own page geometry.

        In OOXML a ``w:sectPr`` describes the section that *ends* there, so the
        paragraphs / tables preceding it are laid out with that geometry.
        """

        body = self.package.body()
        if body is None:
            raise ValueError("无法解析 DOCX 文件：document.xml 缺少 w:body 节点")
        out: List[_Section] = []
        pending: List[Any] = []
        for child in body:
            name = _localname(child)
            if name == "p":
                ppr = child.find(_w("pPr"))
                section = ppr.find(_w("sectPr")) if ppr is not None else None
                pending.append(self.paragraph(child))
                if section is not None:
                    out.append(_Section(pending, self.geometry(section)))
                    pending = []
            elif name == "tbl":
                pending.append(self.table(child))
            elif name == "sectPr":
                out.append(_Section(pending, self.geometry(child)))
                pending = []
        if pending or not out:
            out.append(_Section(pending, _Geometry.default()))
        return out


_VML_LENGTH_UNITS = {"pt": 1.0, "cm": 28.3465, "mm": 2.83465, "in": 72.0, "px": 0.75}


def _vml_style_size(pict: ET.Element) -> Optional[Tuple[float, float]]:
    """Parse ``style="width:120pt;height:60pt"`` off a VML shape into points."""

    style = (pict.get("style") or "").lower()
    if not style:
        return None
    values: Dict[str, float] = {}
    for part in style.split(";"):
        if ":" not in part:
            continue
        key, _, value = part.partition(":")
        key = key.strip()
        if key in ("width", "height"):
            match = re.search(r"(-?\d+(?:\.\d+)?)\s*(pt|cm|mm|in|px)?", value.strip())
            if match:
                unit = match.group(2) or "px"
                values[key] = float(match.group(1)) * _VML_LENGTH_UNITS.get(unit, 1.0)
    if "width" in values and "height" in values:
        return values["width"], values["height"]
    return None


def _style_from_rpr(
    rpr: Optional[ET.Element], size: float, bold: bool, italic: bool
) -> Tuple[float, bool, bool]:
    if rpr is None:
        return size, bold, italic
    sz = rpr.find(_w("sz"))
    half = _attr_float(sz, "val") if sz is not None else None
    if half is None:
        sz_cs = rpr.find(_w("szCs"))
        half = _attr_float(sz_cs, "val") if sz_cs is not None else None
    if half:
        size = max(4.0, min(144.0, half / 2.0))
    bold_el = rpr.find(_w("b"))
    if bold_el is not None:
        bold = _flag_on(bold_el)
    italic_el = rpr.find(_w("i"))
    if italic_el is not None:
        italic = _flag_on(italic_el)
    return size, bold, italic


def _is_cjk(char: str) -> bool:
    code = ord(char)
    return (
        0x2000 <= code <= 0x206D
        or 0x2200 <= code <= 0x22FF
        or 0x3000 <= code <= 0x303F
        or 0x3040 <= code <= 0x30FF
        or 0x3400 <= code <= 0x4DBF
        or 0x4E00 <= code <= 0x9FFF
        or 0xAC00 <= code <= 0xD7AF
        or 0xF900 <= code <= 0xFAFF
        or 0xFF00 <= code <= 0xFFEF
    )


def _split_text(
    text: str, size: float, bold: bool, italic: bool, source: str = "text"
) -> List[_Atom]:
    """Split a text run into wrap-friendly atoms (CJK per char, words whole)."""

    atoms: List[_Atom] = []
    word: List[str] = []
    spaces: List[str] = []

    def make(content: str, kind: str) -> _Atom:
        return _Atom(
            kind=kind, text=content, size=size, bold=bold, italic=italic, source=source
        )

    def flush_word() -> None:
        if word:
            atoms.append(make("".join(word), "text"))
            word.clear()

    def flush_spaces() -> None:
        if spaces:
            atoms.append(make("".join(spaces), "space"))
            spaces.clear()

    for char in text:
        if char in "\n\x0b\x0c":
            flush_word()
            flush_spaces()
            atoms.append(_Atom(kind="break"))
            continue
        if char in "\t\r":
            flush_word()
            flush_spaces()
            atoms.append(_Atom(kind="tab", text="\t", size=size))
            continue
        if char.isspace():
            flush_word()
            spaces.append(" ")
            continue
        flush_spaces()
        if _is_cjk(char):
            previous = atoms[-1] if atoms else None
            if (
                char in _NO_BREAK_BEFORE
                and previous is not None
                and previous.kind == "text"
                and previous.size == size
            ):
                previous.text += char
                continue
            flush_word()
            atoms.append(make(char, "text"))
        else:
            word.append(char)
    flush_word()
    flush_spaces()
    return atoms


# ---------------------------------------------------------------------------
# Geometry + the builtin renderer
# ---------------------------------------------------------------------------
@dataclass
class _Geometry:
    width: float = A4_WIDTH_PT
    height: float = A4_HEIGHT_PT
    left: float = DEFAULT_MARGIN_PT
    right: float = DEFAULT_MARGIN_PT
    top: float = DEFAULT_MARGIN_PT
    bottom: float = DEFAULT_MARGIN_PT
    gutter: float = 0.0

    @classmethod
    def default(cls) -> "_Geometry":
        return cls()

    @property
    def content_width(self) -> float:
        return max(40.0, self.width - self.left - self.right)

    @property
    def content_height(self) -> float:
        return max(40.0, self.height - self.top - self.bottom)

    @property
    def bottom_limit(self) -> float:
        return self.height - self.bottom


def _find_font(candidates: Sequence[str]) -> Optional[str]:
    override = (os.environ.get("HYBRID_DOCX_FONT") or "").strip()
    if override and os.path.isfile(override):
        return override
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return None


class _BuiltinRenderer:
    """Pure-Python OOXML -> paginated A4 PDF renderer on top of PyMuPDF."""

    CELL_PAD_X = 5.0
    CELL_PAD_Y = 3.5
    BASE_LINE_FACTOR = 1.22
    TEXT_ASCENT = 0.86
    TAB_WIDTH = 36.0

    def __init__(self, package: _Package, output_pdf: Path) -> None:
        self.package = package
        self.parser = _BlockParser(package)
        self.output_pdf = output_pdf
        self.geometry = _Geometry.default()
        self.doc = fitz.open()
        self.page: Optional[fitz.Page] = None
        self.y = 0.0
        self.font_paths = {
            "regular": _find_font(_CJK_FONT_CANDIDATES),
            "bold": _find_font(_BOLD_FONT_CANDIDATES),
        }
        self.font_aliases = {"regular": "DxCjk", "bold": "DxCjkBold"}
        self._faces: Dict[str, Any] = {}
        self._measure_cache: Dict[Tuple[str, float, bool], float] = {}

    # -- fonts -------------------------------------------------------------
    def _face(self, weight: str) -> Any:
        if weight in self._faces:
            return self._faces[weight]
        path = self.font_paths.get(weight)
        if weight == "bold" and not path:
            path = self.font_paths.get("regular")
        face = None
        if path:
            try:
                face = fitz.Font(fontfile=path)
            except Exception:  # pragma: no cover - unreadable system font
                face = None
        if face is None:
            try:
                face = fitz.Font(fontname="china-s")
            except Exception:  # pragma: no cover - very old PyMuPDF
                face = None
        self._faces[weight] = face
        return face

    def _font_kwargs(self, bold: bool) -> Dict[str, Any]:
        weight = "bold" if (bold and self.font_paths.get("bold")) else "regular"
        path = self.font_paths.get(weight)
        if path:
            return {"fontname": self.font_aliases[weight], "fontfile": path}
        return {"fontname": "china-s"}

    def _measure(self, text: str, size: float, bold: bool) -> float:
        if not text:
            return 0.0
        key = (text, round(size, 2), bool(bold))
        cached = self._measure_cache.get(key)
        if cached is not None:
            return cached
        weight = "bold" if (bold and self.font_paths.get("bold")) else "regular"
        value: float
        if self.font_paths.get(weight):
            try:
                value = float(self._face(weight).text_length(text, fontsize=size))
            except Exception:  # pragma: no cover - defensive
                value = len(text) * size * 0.55
        elif self.font_paths.get("regular"):
            try:
                value = float(self._face("regular").text_length(text, fontsize=size))
            except Exception:  # pragma: no cover - defensive
                value = len(text) * size * 0.55
        else:
            try:
                value = float(
                    fitz.get_text_length(text, fontname="china-s", fontsize=size)
                )
            except Exception:  # pragma: no cover - defensive
                value = len(text) * size * 0.55
        value = max(0.0, value)
        self._measure_cache[key] = value
        return value

    # -- page plumbing -----------------------------------------------------
    def _new_page(self, geometry: Optional[_Geometry] = None) -> fitz.Page:
        if geometry is not None:
            self.geometry = geometry
        self.page = self.doc.new_page(
            width=self.geometry.width, height=self.geometry.height
        )
        self.y = self.geometry.top
        return self.page

    def _ensure_page(self) -> fitz.Page:
        if self.page is None:
            return self._new_page()
        return self.page

    def _reserve(self, needed: float) -> bool:
        """Open a fresh page when ``needed`` pt no longer fit; report whether."""

        self._ensure_page()
        assert self.page is not None
        if self.y + needed <= self.geometry.bottom_limit:
            return False
        if self.y <= self.geometry.top + 1e-6:
            return False  # a single oversized block: draw it anyway
        self._new_page()
        return True

    # -- wrapping ----------------------------------------------------------
    def _measure_atoms(self, atoms: Sequence[_Atom]) -> None:
        for atom in atoms:
            if atom.kind in ("text", "space"):
                if atom.width:
                    continue
                atom.width = self._measure(atom.text, atom.size, atom.bold)
                atom.height = atom.size * self.BASE_LINE_FACTOR
                atom.ascent = atom.size * self.TEXT_ASCENT
            elif atom.kind == "image" and atom.image is not None:
                atom.width = atom.image.width_pt
                atom.height = atom.image.height_pt
                atom.ascent = atom.image.height_pt
            elif atom.kind == "tab" and not atom.width:
                atom.width = self.TAB_WIDTH
                atom.height = atom.size * self.BASE_LINE_FACTOR
                atom.ascent = atom.size * self.TEXT_ASCENT

    @staticmethod
    def _seal(line: _Line) -> None:
        if not line.atoms:
            if line.height <= 0:
                line.height = _NORMAL_SIZE_PT * 0.9
                line.ascent = _NORMAL_SIZE_PT * 0.7
            return
        height = 0.0
        ascent = 0.0
        width = 0.0
        for atom in line.atoms:
            height = max(height, atom.height)
            ascent = max(ascent, atom.ascent)
            width += atom.width
        line.height = height
        line.ascent = ascent
        line.width = width

    def _wrap(self, atoms: Sequence[_Atom], avail: float) -> List[_Line]:
        """Greedy line breaker; returns at least one (possibly empty) line."""

        avail = max(20.0, avail)
        lines: List[_Line] = []
        current = _Line()
        x = 0.0

        def close(line: _Line) -> None:
            while line.atoms and line.atoms[-1].kind == "space":
                line.atoms.pop()
            self._seal(line)

        for atom in atoms:
            kind = atom.kind
            if kind == "break":
                close(current)
                lines.append(current)
                current = _Line()
                x = 0.0
                continue
            if kind == "pagebreak":
                close(current)
                current.page_break_after = True
                lines.append(current)
                current = _Line()
                x = 0.0
                continue
            width = atom.width
            if kind == "tab":
                width = max(12.0, self.TAB_WIDTH - (x % self.TAB_WIDTH))
                atom.width = width
            elif kind == "image" and width > avail:
                scale = avail / max(width, 1e-6)
                atom.width = avail
                atom.height = max(8.0, atom.height * scale)
                width = atom.width
            if x + width > avail + 1e-6 and current.atoms:
                close(current)
                lines.append(current)
                current = _Line()
                x = 0.0
                if kind == "space":
                    continue
            elif not current.atoms and kind == "space":
                continue
            current.atoms.append(atom)
            x += width
        close(current)
        lines.append(current)
        return lines

    # -- drawing -----------------------------------------------------------
    def _draw_atom(self, atom: _Atom, x: float, baseline: float) -> None:
        if self.page is None:
            return
        if atom.kind in ("text", "space"):
            if not atom.text:
                return
            kwargs = self._font_kwargs(atom.bold)
            try:
                if atom.bold and not self.font_paths.get("bold"):
                    # No bold face available: fake it with fill + stroke.
                    self.page.insert_text(
                        (x, baseline),
                        atom.text,
                        fontsize=atom.size,
                        color=(0, 0, 0),
                        render_mode=1,
                        border_width=max(0.25, atom.size * 0.03),
                        **kwargs,
                    )
                else:
                    self.page.insert_text(
                        (x, baseline),
                        atom.text,
                        fontsize=atom.size,
                        color=(0, 0, 0),
                        **kwargs,
                    )
            except Exception:  # pragma: no cover - MuPDF hard failure
                self.parser.warnings.append(f"文本渲染失败：{atom.text[:12]}")
        elif atom.kind == "image" and atom.image is not None:
            top = baseline - atom.height
            rect = fitz.Rect(x, top, x + atom.width, baseline)
            try:
                self.page.insert_image(rect, stream=atom.image.data)
            except Exception:
                self.parser.warnings.append(f"内嵌图片渲染失败：{atom.image.part}")

    def _emit_line(self, line: _Line, para: _Paragraph, origin_x: float, avail: float) -> None:
        self._ensure_page()
        offset = 0.0
        if line.atoms and para.align == "center":
            offset = max(0.0, (avail - line.width) / 2.0)
        elif line.atoms and para.align == "right":
            offset = max(0.0, avail - line.width)
        baseline = self.y + line.ascent
        x = origin_x + offset
        index = 0
        while index < len(line.atoms):
            atom = line.atoms[index]
            if atom.kind == "image":
                self._draw_atom(atom, x, self.y + atom.height)
                x += atom.width
                index += 1
                continue
            if atom.kind not in ("text", "space"):
                x += atom.width
                index += 1
                continue
            # Coalesce consecutive atoms that share font + size: one text-show
            # operation per visual chunk keeps PDF text extraction sane.
            style = (atom.size, atom.bold, atom.italic)
            chunk: List[str] = []
            chunk_width = 0.0
            while index < len(line.atoms):
                neighbour = line.atoms[index]
                if neighbour.kind not in ("text", "space"):
                    break
                if (neighbour.size, neighbour.bold, neighbour.italic) != style:
                    break
                chunk.append(neighbour.text)
                chunk_width += neighbour.width
                index += 1
            merged = _Atom(
                kind="text",
                text="".join(chunk),
                size=style[0],
                bold=style[1],
                italic=style[2],
                width=chunk_width,
            )
            self._draw_atom(merged, x, baseline)
            x += chunk_width

    def flow_paragraph(self, para: _Paragraph) -> None:
        if para.page_break_before and self.page is not None:
            self._new_page()
        self._measure_atoms(para.atoms)
        avail = max(
            20.0, self.geometry.content_width - para.indent_left - para.indent_right
        )
        lines = self._wrap(para.atoms, avail)
        self._ensure_page()
        if para.space_before:
            self.y = min(self.y + para.space_before, self.geometry.bottom_limit)
        for line in lines:
            step = line.height * para.line_spacing
            if not line.atoms:
                # Blank paragraph / trailing break: keep a modest leading.
                step = min(step, _NORMAL_SIZE_PT * 1.1)
            self._reserve(step)
            self._emit_line(line, para, self.geometry.left + para.indent_left, avail)
            self.y += step
            if line.page_break_after:
                self._new_page()
        if para.space_after:
            self._ensure_page()
            self.y = min(self.y + para.space_after, self.geometry.bottom_limit)

    # -- tables ------------------------------------------------------------
    def flow_table(self, table: Dict[str, Any]) -> None:
        rows: List[Dict[str, Any]] = table.get("rows") or []
        if not rows:
            return
        grid = [float(value) for value in (table.get("grid") or []) if float(value) > 0]
        max_columns = 1
        for row in rows:
            end = sum(max(1, int(cell["span"])) for cell in row["cells"])
            max_columns = max(max_columns, end)
        if len(grid) < max_columns or not grid:
            grid = [self.geometry.content_width / max_columns] * max_columns
        total = sum(grid[:max_columns])
        if total <= 0:
            grid = [self.geometry.content_width / max_columns] * max_columns
            total = sum(grid)
        available = self.geometry.content_width
        if total > available:
            factor = available / total
            grid = [value * factor for value in grid]
        grid = grid[:max_columns] or [available]

        anchors: Dict[Tuple[int, int], Dict[str, Any]] = {}
        column_anchor: Dict[int, Dict[str, Any]] = {}
        laid_rows: List[List[Dict[str, Any]]] = []
        for row_index, row in enumerate(rows):
            laid: List[Dict[str, Any]] = []
            column = 0
            for cell in row["cells"]:
                while (
                    column in column_anchor
                    and column_anchor[column]["row"]
                    + column_anchor[column]["rowspan"]
                    > row_index
                ):
                    held = column_anchor[column]
                    if (held["row"], held["col"]) not in anchors:
                        anchors[(held["row"], held["col"])] = held
                    laid.append({"anchor": held, "ghost": True})
                    column += held["span"]
                span = max(1, int(cell["span"]))
                anchor = None
                if cell["vmerge"] == "continue" and column in column_anchor:
                    candidate = column_anchor[column]
                    if candidate["row"] < row_index:
                        candidate["rowspan"] += 1
                        anchor = candidate
                if anchor is None:
                    anchor = {
                        "row": row_index,
                        "col": column,
                        "span": span,
                        "rowspan": 1,
                        "paragraphs": cell["paragraphs"],
                    }
                    anchors[(row_index, column)] = anchor
                    column_anchor[column] = anchor
                    laid.append({"anchor": anchor, "ghost": False})
                else:
                    laid.append({"anchor": anchor, "ghost": True})
                column += span
            while column < max_columns:
                held = column_anchor.get(column)
                if held is not None and held["row"] + held["rowspan"] > row_index:
                    laid.append({"anchor": held, "ghost": True})
                    column += held["span"]
                    continue
                blank = {
                    "row": row_index,
                    "col": column,
                    "span": 1,
                    "rowspan": 1,
                    "paragraphs": [_Paragraph()],
                }
                anchors[(row_index, column)] = blank
                column_anchor[column] = blank
                laid.append({"anchor": blank, "ghost": False})
                column += 1
            laid_rows.append(laid)

        for key, anchor in anchors.items():
            row_index, column = key
            width = sum(grid[column : column + anchor["span"]]) - 2 * self.CELL_PAD_X
            width = max(12.0, width)
            paragraphs: List[Tuple[_Paragraph, List[_Line]]] = []
            text_height = 0.0
            for para in anchor["paragraphs"]:
                para = self._cell_paragraph(para)
                self._measure_atoms(para.atoms)
                para_avail = max(12.0, width - para.indent_left - para.indent_right)
                lines = self._wrap(para.atoms, para_avail)
                text_height += para.space_before + para.space_after
                for line in lines:
                    text_height += line.height * para.line_spacing
                paragraphs.append((para, lines))
            anchor["width"] = width
            anchor["laid"] = paragraphs
            anchor["text_height"] = text_height

        # Pass A: decide the page and top offset of every table row.
        placed: List[Tuple[fitz.Page, float, float]] = []
        for row_index, row in enumerate(rows):
            needed = float(row.get("height") or 0.0)
            for cell in laid_rows[row_index]:
                if cell["ghost"]:
                    continue
                anchor = cell["anchor"]
                share = max(1, int(anchor["rowspan"]))
                own = (float(anchor["text_height"]) + 2 * self.CELL_PAD_Y) / share
                needed = max(needed, own)
            needed = max(needed, 14.0)
            self._reserve(needed)
            placed.append((self._ensure_page(), self.y, needed))
            self.y += needed

        # Pass B: cell borders, then wrapped cell text across page segments.
        for anchor in anchors.values():
            row_start = int(anchor["row"])
            row_end = row_start + int(anchor["rowspan"])
            column = int(anchor["col"])
            span = int(anchor["span"])
            x0 = self.geometry.left + sum(grid[:column])
            x1 = x0 + sum(grid[column : column + span])
            segments: List[Tuple[fitz.Page, float, float]] = []
            index = row_start
            while index < row_end and index < len(placed):
                page, top, height = placed[index]
                bottom = top + height
                last = index
                while last + 1 < row_end and last + 1 < len(placed):
                    next_page, next_top, next_height = placed[last + 1]
                    if next_page is not page:
                        break
                    bottom = next_top + next_height
                    last += 1
                segments.append((page, top, bottom))
                index = last + 1
            flat: List[Tuple[_Paragraph, _Line]] = []
            for para, lines in anchor["laid"]:
                for line in lines:
                    flat.append((para, line))
            cursor = 0
            for segment_index, (page, top, bottom) in enumerate(segments):
                try:
                    page.draw_rect(fitz.Rect(x0, top, x1, bottom), color=(0, 0, 0), width=0.6)
                except Exception:  # pragma: no cover - defensive
                    continue
                cursor_y = top + self.CELL_PAD_Y
                while cursor < len(flat):
                    para, line = flat[cursor]
                    step = line.height * para.line_spacing
                    if cursor_y + step > bottom and segment_index + 1 < len(segments):
                        break
                    avail = max(
                        12.0,
                        (x1 - x0)
                        - 2 * self.CELL_PAD_X
                        - para.indent_left
                        - para.indent_right,
                    )
                    self.page = page
                    self.y = cursor_y
                    self._emit_line(
                        line, para, x0 + self.CELL_PAD_X + para.indent_left, avail
                    )
                    cursor_y += step
                    cursor += 1

        if placed:
            page, top, height = placed[-1]
            self.page = page
            self.y = min(top + height + 2.0, self.geometry.height - 1.0)

    @staticmethod
    def _cell_paragraph(para: _Paragraph) -> _Paragraph:
        para.line_spacing = min(para.line_spacing, 1.15)
        para.space_before = min(para.space_before, 2.0)
        para.space_after = min(para.space_after, 2.0)
        para.page_break_before = False
        return para

    # -- driver ------------------------------------------------------------
    def render(self) -> Dict[str, Any]:
        sections = self.parser.sections()
        # Page geometry of the first section applies from the very first page.
        if sections:
            self.geometry = sections[0].geometry
        for index, section in enumerate(sections):
            self.geometry = section.geometry
            if index:
                # A section break starts a new page (with the new geometry).
                self._new_page(section.geometry)
            for item in section.items:
                if isinstance(item, dict):  # table
                    self.flow_table(item)
                else:
                    self.flow_paragraph(item)
        if self.page is None:
            self._new_page()
        # Without subsetting, a full CJK TrueType collection (~20 MB) would be
        # embedded in every generated PDF.
        try:
            self.doc.subset_fonts()
        except Exception:  # pragma: no cover - fontTools missing / odd font
            pass
        self.doc.save(str(self.output_pdf), garbage=3, deflate=True)
        page_count = int(self.doc.page_count)
        self.doc.close()
        return {
            "backend": "builtin",
            "pdf_path": str(self.output_pdf),
            "page_count": page_count,
            "paragraphs": int(self.parser.counters["paragraphs"]),
            "tables": int(self.parser.counters["tables"]),
            "images": int(self.parser.counters["images"]),
            "math": int(self.parser.counters["math"]),
            "font": self.font_paths.get("regular") or "china-s",
            "warnings": list(dict.fromkeys(self.parser.warnings)),
        }


# ---------------------------------------------------------------------------
# LibreOffice backend
# ---------------------------------------------------------------------------
_LIBREOFFICE_WINDOWS_PATHS = (
    r"C:\Program Files\LibreOffice\program\soffice.exe",
    r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
    r"C:\Program Files\LibreOffice\program\soffice.bin",
)
_LIBREOFFICE_OTHER_PATHS = (
    "/usr/bin/soffice",
    "/usr/bin/libreoffice",
    "/usr/lib/libreoffice/program/soffice",
    "/opt/libreoffice/program/soffice",
    "/Applications/LibreOffice.app/Contents/MacOS/soffice",
)


def _find_libreoffice() -> Optional[str]:
    for name in ("soffice", "libreoffice"):
        found = shutil.which(name)
        if found:
            return found
    for candidate in _LIBREOFFICE_WINDOWS_PATHS + _LIBREOFFICE_OTHER_PATHS:
        if os.path.isfile(candidate):
            return candidate
    return None


def _run_quiet(
    command: Sequence[str],
    timeout_sec: float,
    env: Optional[Dict[str, str]] = None,
) -> subprocess.CompletedProcess:
    kwargs: Dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "timeout": max(5.0, float(timeout_sec)),
        "env": env,
    }
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if flags:
            kwargs["creationflags"] = flags
    return subprocess.run(list(command), **kwargs)


def _scratch_dir(parent: Path, tag: str) -> str:
    """Create a scratch directory, preferring the (definitely writable) output folder."""

    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError:  # pragma: no cover - defensive
        pass
    for base in (str(parent), None):
        try:
            return tempfile.mkdtemp(prefix=f"_docx_{tag}_", dir=base)
        except OSError:
            continue
    return tempfile.mkdtemp(prefix=f"_docx_{tag}_")


def _file_url(path: Path) -> str:
    text = str(path).replace("\\", "/")
    if not text.startswith("/"):
        text = "/" + text
    return "file://" + text


def _convert_with_libreoffice(
    package: _Package, docx_path: Path, output_pdf: Path, timeout_sec: float
) -> Dict[str, Any]:
    exe = _find_libreoffice()
    if not exe:
        raise _BackendUnavailable("未检测到 LibreOffice（soffice / libreoffice）")
    scratch = _scratch_dir(output_pdf.parent, "lo")
    try:
        env = dict(os.environ)
        env["HOME"] = scratch
        profile = Path(scratch) / "profile"
        command = [
            exe,
            f"-env:UserInstallation={_file_url(profile)}",
            "--headless",
            "--norestore",
            "--nofirststartwizard",
            "--convert-to",
            "pdf:writer_pdf_Export",
            "--outdir",
            scratch,
            str(docx_path),
        ]
        try:
            _run_quiet(command, timeout_sec, env=env)
        except subprocess.TimeoutExpired as exc:
            raise _BackendUnavailable(f"LibreOffice 转换超时（{timeout_sec:.0f}s）") from exc
        except OSError as exc:
            raise _BackendUnavailable(f"LibreOffice 无法启动：{exc}") from exc
        produced = sorted(
            Path(scratch).glob("*.pdf"),
            key=lambda item: item.stat().st_mtime,
            reverse=True,
        )
        if not produced:
            raise _BackendUnavailable("LibreOffice 未生成任何 PDF 文件")
        shutil.move(str(produced[0]), str(output_pdf))
        pages = _pdf_page_count(output_pdf)
        if pages <= 0:
            raise _BackendUnavailable("LibreOffice 生成的 PDF 无法打开")
        return {
            "backend": "libreoffice",
            "tool": exe,
            "pdf_path": str(output_pdf),
            "page_count": pages,
        }
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


# ---------------------------------------------------------------------------
# Microsoft Word / WPS Office COM backend (Windows only)
# ---------------------------------------------------------------------------
_WORD_EXE_CANDIDATES = (
    r"C:\Program Files\Microsoft Office\root\Office16\WINWORD.EXE",
    r"C:\Program Files (x86)\Microsoft Office\root\Office16\WINWORD.EXE",
    r"C:\Program Files\Microsoft Office\Office15\WINWORD.EXE",
    r"C:\Program Files (x86)\Microsoft Office\Office15\WINWORD.EXE",
    r"C:\Program Files\Microsoft Office\Office14\WINWORD.EXE",
    r"C:\Program Files (x86)\Microsoft Office\Office14\WINWORD.EXE",
)
_WPS_EXE_CANDIDATES = (
    r"C:\Program Files (x86)\Kingsoft\WPS Office\ksolaunch.exe",
    r"C:\Program Files\Kingsoft\WPS Office\ksolaunch.exe",
    r"C:\Program Files (x86)\WPS Office\ksolaunch.exe",
)

#: Hard cap for a single Word/WPS COM automation attempt (seconds).
_COM_TIMEOUT_CAP_SEC = 15.0

_PS_DOCX_TO_PDF = """
$ErrorActionPreference = 'Stop'
try {{
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
    $OutputEncoding = [System.Text.Encoding]::UTF8
}} catch {{}}
$src = '{src}'
$dst = '{dst}'
$progids = @({progids})
$app = $null
$doc = $null
foreach ($prog in $progids) {{
    try {{
        $app = New-Object -ComObject $prog
    }} catch {{
        $app = $null
        continue
    }}
    try {{
        try {{ $app.Visible = $false }} catch {{}}
        try {{ $app.DisplayAlerts = 0 }} catch {{}}
        $doc = $app.Documents.Open($src)
        try {{
            $doc.ExportAsFixedFormat($dst, 17)
        }} catch {{
            $doc.SaveAs([ref]$dst, [ref]17)
        }}
        Write-Output ("DOCXPDF-OK " + $prog)
        break
    }} catch {{
        Write-Output ("DOCXPDF-ERR " + $_.Exception.Message)
    }} finally {{
        if ($doc -ne $null) {{
            try {{ $doc.Close($false) }} catch {{}}
            try {{ [void][Runtime.InteropServices.Marshal]::ReleaseComObject($doc) }} catch {{}}
            $doc = $null
        }}
        if ($app -ne $null) {{
            try {{ $app.Quit() }} catch {{}}
            try {{ [void][Runtime.InteropServices.Marshal]::ReleaseComObject($app) }} catch {{}}
            $app = $null
        }}
    }}
}}
"""


def _find_powershell() -> Optional[str]:
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    for candidate in (
        Path(root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe",
        Path(root) / "SysWOW64" / "WindowsPowerShell" / "v1.0" / "powershell.exe",
    ):
        if candidate.is_file():
            return str(candidate)
    return shutil.which("powershell")  # pragma: no cover - unusual install


def _registry_has(key: str) -> bool:
    if os.name != "nt":
        return False
    try:
        import winreg

        for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                with winreg.OpenKey(root, key):
                    return True
            except OSError:
                continue
    except Exception:  # pragma: no cover - defensive
        return False
    return False


def _office_progid_candidates() -> List[str]:
    """Fast, non-blocking detection of a Word / WPS COM server."""

    found: List[str] = []
    if os.name != "nt":
        return found
    word = any(os.path.isfile(candidate) for candidate in _WORD_EXE_CANDIDATES)
    if not word:
        word = _registry_has(r"SOFTWARE\Classes\Word.Application\CurVer") or _registry_has(
            r"SOFTWARE\Classes\Word.Application"
        )
    if word:
        found.append("Word.Application")
    wps = any(os.path.isfile(candidate) for candidate in _WPS_EXE_CANDIDATES)
    if not wps:
        wps = _registry_has(r"SOFTWARE\Classes\KWPS.Application")
    local = os.environ.get("LOCALAPPDATA") or ""
    if not wps and local:
        wps = (Path(local) / "Kingsoft" / "WPS Office").is_dir()
    if wps:
        found.extend(["KWPS.Application", "Kwps.Application"])
    return found


def _convert_with_office_com(
    package: _Package, docx_path: Path, output_pdf: Path, timeout_sec: float
) -> Dict[str, Any]:
    if os.name != "nt":
        raise _BackendUnavailable("Office COM 后端仅在 Windows 上可用")
    progids = _office_progid_candidates()
    if not progids:
        raise _BackendUnavailable("未检测到 Microsoft Word / WPS Office")
    shell = _find_powershell()
    if not shell:
        raise _BackendUnavailable("找不到 powershell.exe")
    scratch = _scratch_dir(output_pdf.parent, "com")
    script_path = Path(scratch) / "docx2pdf.ps1"
    try:
        listing = ", ".join("'" + item.replace("'", "''") + "'" for item in progids)
        script = _PS_DOCX_TO_PDF.format(
            src=str(Path(docx_path).resolve()).replace("'", "''"),
            dst=str(Path(output_pdf).resolve()).replace("'", "''"),
            progids=listing,
        )
        script_path.write_text(script, encoding="utf-8")
        # COM automation is capped well below the caller's budget so a Word
        # first-start dialog can never hang the caller.  A refusal is cached by
        # the caller loop, so the penalty is paid at most once per process.
        probe_timeout = max(5.0, min(float(timeout_sec), _COM_TIMEOUT_CAP_SEC))
        try:
            completed = _run_quiet(
                [
                    shell,
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(script_path),
                ],
                probe_timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise _BackendUnavailable(
                f"Word/WPS COM 转换超时（{probe_timeout:.0f}s）"
            ) from exc
        except OSError as exc:
            raise _BackendUnavailable(f"PowerShell 无法启动：{exc}") from exc
        output = ""
        for stream in (completed.stdout, completed.stderr):
            if stream:
                output += stream.decode("utf-8", "replace") if isinstance(stream, bytes) else str(stream)
        if not output_pdf.is_file() or output_pdf.stat().st_size == 0:
            raise _BackendUnavailable(f"Word/WPS COM 未导出 PDF：{output.strip()[:180]}")
        pages = _pdf_page_count(output_pdf)
        if pages <= 0:
            raise _BackendUnavailable("Word/WPS COM 导出的 PDF 无法打开")
        server = ""
        for line in output.splitlines():
            if line.startswith("DOCXPDF-OK "):
                server = line.split(" ", 1)[1].strip()
                break
        return {
            "backend": "office_com",
            "tool": shell,
            "com_server": server,
            "pdf_path": str(output_pdf),
            "page_count": pages,
        }
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


# ---------------------------------------------------------------------------
# Shared helpers / dispatch
# ---------------------------------------------------------------------------
def _pdf_page_count(pdf_path: Path) -> int:
    try:
        doc = fitz.open(str(pdf_path))
    except Exception:
        return 0
    try:
        return int(doc.page_count)
    finally:
        doc.close()


def _count_blocks(package: _Package) -> Dict[str, int]:
    """Quick structural counters (used for the external backends)."""

    counts = {"paragraphs": 0, "tables": 0, "images": 0, "math": 0}
    body = package.body()
    if body is None:
        return counts
    for element in body.iter():
        name = _localname(element)
        if name == "p":
            counts["paragraphs"] += 1
        elif name == "tbl":
            counts["tables"] += 1
        elif name in ("oMath", "oMathPara"):
            counts["math"] += 1
        elif name in ("blip", "imagedata"):
            counts["images"] += 1
    return counts


def _convert_with_builtin(
    package: _Package, docx_path: Path, output_pdf: Path, timeout_sec: float
) -> Dict[str, Any]:
    return _BuiltinRenderer(package, output_pdf).render()


_BACKEND_RUNNERS: Dict[str, Any] = {
    "libreoffice": _convert_with_libreoffice,
    "office_com": _convert_with_office_com,
    "builtin": _convert_with_builtin,
}


def docx_backend_available(backend: str) -> bool:
    """Cheap availability probe for callers that want to show a hint."""

    name = (backend or "auto").strip().lower()
    if name in ("", "auto", "builtin"):
        return True
    if name == "libreoffice":
        return _find_libreoffice() is not None
    if name == "office_com":
        return bool(_office_progid_candidates())
    return False


#: Environment override honoured for ``backend="auto"``.  Setting it to a
#: concrete backend (e.g. ``builtin``) pins the converter, which is handy on
#: machines where Word/WPS automation is unavailable or simply too slow.
BACKEND_ENV_VAR = "HYBRID_DOCX_BACKEND"


def _auto_order() -> List[str]:
    override = (os.environ.get(BACKEND_ENV_VAR) or "").strip().lower()
    if override == "auto":
        override = ""
    if override and override in _BACKEND_RUNNERS:
        return [override, "builtin"] if override != "builtin" else ["builtin"]
    return ["libreoffice", "office_com", "builtin"]


#: Remember which optional backends proved unusable in this process, so a slow
#: LibreOffice / Office COM probe is not repeated on every single conversion.
_BACKEND_FAILURES: Dict[str, str] = {}


def reset_docx_backend_cache() -> None:
    """Forget cached "this backend is unavailable" verdicts."""

    _BACKEND_FAILURES.clear()


def convert_docx_to_pdf(
    docx_path: Union[str, Path],
    output_pdf_path: Union[str, Path],
    *,
    backend: str = "auto",
    timeout_sec: float = 120.0,
) -> Dict[str, Any]:
    """Convert a ``.docx`` into a paginated PDF.

    Parameters
    ----------
    docx_path:
        Source ``.docx``; must exist and be a valid OOXML ZIP package.
    output_pdf_path:
        Destination PDF.  Parent directories are created.
    backend:
        ``"auto"`` (default) tries LibreOffice, then Word/WPS COM, then the
        built-in pure-Python renderer.  ``"libreoffice"``, ``"office_com"`` and
        ``"builtin"`` force exactly one backend.
    timeout_sec:
        Hard wall-clock limit for every external tool invocation.

    Returns
    -------
    dict
        ``backend``, ``pdf_path``, ``page_count`` plus ``paragraphs`` /
        ``tables`` / ``images`` / ``math`` counters, the resolved ``font`` and a
        ``warnings`` list for the builtin renderer.

    Raises
    ------
    FileNotFoundError
        When ``docx_path`` does not exist.
    ValueError
        When the file is not a valid ``.docx`` package (bad ZIP, no
        ``word/document.xml``) or ``backend`` is unknown.
    RuntimeError
        When an explicitly requested backend cannot produce a PDF.
    """

    requested = (backend or "auto").strip().lower()
    if requested not in DOC_BACKENDS:
        raise ValueError(
            "未知的 DOCX 转换后端："
            + repr(backend)
            + "，可选值为 "
            + ", ".join(DOC_BACKENDS)
        )
    docx = Path(str(docx_path)).expanduser()
    output = Path(str(output_pdf_path)).expanduser()
    if not docx.is_file():
        raise FileNotFoundError(f"DOCX 文件不存在：{docx}")
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:  # pragma: no cover - defensive
        raise ValueError(f"无法创建输出目录：{output.parent}（{exc}）") from exc

    started = time.monotonic()
    package = _Package(docx)
    try:
        order = _auto_order() if requested == "auto" else [requested]
        notes: List[str] = []
        for name in order:
            if name != "builtin" and requested == "auto" and name in _BACKEND_FAILURES:
                notes.append(f"{name}: 已跳过（{_BACKEND_FAILURES[name]}）")
                continue
            try:
                info = _BACKEND_RUNNERS[name](package, docx, output, float(timeout_sec))
            except _BackendUnavailable as exc:
                notes.append(f"{name}: {exc}")
                if requested != "auto":
                    raise RuntimeError(f"DOCX 转换后端 {name} 不可用：{exc}") from exc
                if name != "builtin":
                    _BACKEND_FAILURES[name] = str(exc)
                continue
            except (FileNotFoundError, ValueError):
                raise
            except Exception as exc:  # pragma: no cover - backend specific
                notes.append(f"{name}: {exc}")
                if requested != "auto":
                    raise RuntimeError(f"DOCX 转换失败（后端 {name}）：{exc}") from exc
                if name != "builtin":
                    _BACKEND_FAILURES[name] = str(exc)
                continue
            if not Path(info["pdf_path"]).is_file():  # pragma: no cover - defensive
                notes.append(f"{name}: 未生成输出文件")
                if requested != "auto":
                    raise RuntimeError(f"DOCX 转换失败（后端 {name}）：未生成输出文件")
                continue
            counts = _count_blocks(package)
            for key, value in counts.items():
                info.setdefault(key, value)
            info.setdefault("warnings", [])
            info["source_docx"] = str(docx)
            info["elapsed_sec"] = round(time.monotonic() - started, 3)
            if notes:
                info["fallback_notes"] = notes
            return info
        raise RuntimeError("DOCX 转换失败：" + "; ".join(notes))  # pragma: no cover
    finally:
        package.close()


def _main(argv: Optional[Sequence[str]] = None) -> int:  # pragma: no cover - CLI aid
    """``python -m src.docx_converter report.docx [out.pdf] [--backend auto]``"""

    import argparse
    import json as _json

    ap = argparse.ArgumentParser(
        prog="python -m src.docx_converter",
        description="把 .docx 渲染成标准 A4 PDF（LibreOffice / Word·WPS COM / 内置渲染器）",
    )
    ap.add_argument("docx", help="输入 .docx 文件")
    ap.add_argument("pdf", nargs="?", help="输出 PDF（默认与输入同名 .pdf）")
    ap.add_argument("--backend", default="auto", choices=DOC_BACKENDS)
    ap.add_argument("--timeout", type=float, default=120.0)
    args = ap.parse_args(list(argv) if argv is not None else None)
    source = Path(args.docx)
    target = Path(args.pdf) if args.pdf else source.with_suffix(".pdf")
    info = convert_docx_to_pdf(source, target, backend=args.backend, timeout_sec=args.timeout)
    print(_json.dumps(info, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_main())
