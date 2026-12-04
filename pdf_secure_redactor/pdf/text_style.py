"""Read the style of native PDF text so a run can be retyped where it stands.

A PDF has no paragraphs and no reflow: it stores runs of positioned glyphs,
each carrying its own font, size, colour and baseline. That is exactly enough
to retype one run and put it back where the original was, which is what the
in-place editor does - and it is also why the lines around it never move.

Two awkward facts drive most of this module:

* redaction removes every glyph whose box merely *touches* the rectangle, and
  span boxes are built from font metrics, so on tight leading they overlap the
  line above and below. The removal rectangle is therefore trimmed until it
  can only reach the run being replaced;
* embedded fonts are almost always subsetted, so a character the document never
  used simply has no glyph in it. Worse, a subset written as a CID font keeps
  its character-to-glyph map in the PDF rather than in the font program, so
  such a font cannot be asked to draw text at all - not even the very letters
  it does contain.

Hence the order of preference: the embedded font is reused only when it can
draw every character of the new text, otherwise the same typeface is looked up
among the installed system fonts - which for Arial, Times New Roman or Calibri
gives back the identical face - and only if that fails does a standard font
stand in, chosen from the run's own style flags.
"""

from __future__ import annotations

import hashlib
import os
import re
import sys
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Sequence

import fitz

#: Only horizontal runs can be retyped in place: a rotated or vertical one
#: would land somewhere else entirely once redrawn along the baseline.
_HORIZONTAL = (1.0, 0.0)

#: Gap kept between a removal rectangle and the glyphs that must survive.
_CLEARANCE = 0.05

#: Two runs belong to the same line when their baselines agree this closely.
_BASELINE_TOLERANCE = 0.5

#: Right margin used when nothing follows a run on its line.
_PAGE_MARGIN = 4.0

#: Ceiling on the number of font files inspected while indexing the system.
_MAX_INDEXED_FONTS = 4000

_SUBSET_PREFIX = re.compile(r"^[A-Z]{6}\+")
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_STYLE_WORDS = re.compile(
    r"\b(bold|italic|oblique|semibold|demibold|light|black|heavy|medium|"
    r"regular|book|roman|thin|condensed|narrow|extended|nova)\b",
    re.IGNORECASE,
)
_BOLD_WORDS = re.compile(r"bold|black|heavy|semibold|demibold", re.IGNORECASE)
_ITALIC_WORDS = re.compile(r"italic|oblique", re.IGNORECASE)
#: Foundry suffixes that appear in PDF font names but never in family names.
_IGNORED_TOKENS = frozenset(
    {"mt", "ps", "psmt", "std", "pro", "opentype", "truetype", "identity"}
)
#: Weight and slant words safe to drop from the end of a family name.
_TRAILING_STYLE = frozenset(
    {
        "regular",
        "bold",
        "italic",
        "oblique",
        "light",
        "black",
        "semibold",
        "demibold",
        "medium",
        "thin",
        "book",
        "heavy",
    }
)

#: (serif, monospaced, bold, italic) -> PyMuPDF standard font code.
_STANDARD_FONTS = {
    (False, False, False, False): "helv",
    (False, False, True, False): "hebo",
    (False, False, False, True): "heit",
    (False, False, True, True): "hebi",
    (True, False, False, False): "tiro",
    (True, False, True, False): "tibo",
    (True, False, False, True): "tiit",
    (True, False, True, True): "tibi",
    (False, True, False, False): "cour",
    (False, True, True, False): "cobo",
    (False, True, False, True): "coit",
    (False, True, True, True): "cobi",
}

_STANDARD_FAMILIES = {
    "helv": "Helvetica",
    "hebo": "Helvetica",
    "heit": "Helvetica",
    "hebi": "Helvetica",
    "tiro": "Times",
    "tibo": "Times",
    "tiit": "Times",
    "tibi": "Times",
    "cour": "Courier",
    "cobo": "Courier",
    "coit": "Courier",
    "cobi": "Courier",
}


@dataclass(frozen=True, slots=True)
class EditableSpan:
    """One run of native text that can be retyped in place.

    Coordinates are in unrotated page space, the same space used by redaction
    annotations and by :meth:`fitz.Page.insert_text`, so no mapping is needed
    between reading the run and writing it back.
    """

    index: int
    text: str
    rect: tuple[float, float, float, float]
    removal_rect: tuple[float, float, float, float]
    origin: tuple[float, float]
    font_name: str
    font_size: float
    flags: int
    color: tuple[float, float, float]
    ascender: float
    descender: float
    available_width: float

    @property
    def bold(self) -> bool:
        return is_bold(self.font_name, self.flags)

    @property
    def italic(self) -> bool:
        return is_italic(self.font_name, self.flags)

    @property
    def serif(self) -> bool:
        return bool(self.flags & fitz.TEXT_FONT_SERIFED)

    @property
    def monospaced(self) -> bool:
        return bool(self.flags & fitz.TEXT_FONT_MONOSPACED)


@dataclass(frozen=True, slots=True)
class FontChoice:
    """The font that will actually draw a replacement, and what it cost."""

    kind: str
    family: str
    font: fitz.Font
    base14: str | None = None
    fontfile: str | None = None
    fontbuffer: bytes | None = None
    missing: tuple[str, ...] = ()

    @property
    def faithful(self) -> bool:
        """True when the run keeps the very font the PDF carries."""

        return self.kind == "embedded"

    def text_length(self, text: str, font_size: float) -> float:
        try:
            return float(self.font.text_length(text, font_size))
        except (RuntimeError, ValueError):
            return 0.0


def is_bold(font_name: str, flags: int) -> bool:
    return bool(flags & fitz.TEXT_FONT_BOLD) or bool(
        _BOLD_WORDS.search(_spaced(font_name))
    )


def is_italic(font_name: str, flags: int) -> bool:
    return bool(flags & fitz.TEXT_FONT_ITALIC) or bool(
        _ITALIC_WORDS.search(_spaced(font_name))
    )


def _spaced(name: str) -> str:
    """Split a run-together PDF font name into words: ``Arial-BoldMT``."""

    cleaned = _SUBSET_PREFIX.sub("", str(name or ""))
    cleaned = _CAMEL_BOUNDARY.sub(" ", cleaned)
    return re.sub(r"[^A-Za-z0-9]+", " ", cleaned)


def family_key(name: str) -> str:
    """Return a comparable family identity for a PDF or system font name.

    Both sides go through the same reduction, so it does not matter that
    ``TimesNewRomanPSMT`` and ``Times New Roman Regular`` are spelled very
    differently: what matters is that they reduce to the same thing.
    """

    tokens = [token.lower() for token in _STYLE_WORDS.sub(" ", _spaced(name)).split()]
    while tokens and tokens[-1] in _IGNORED_TOKENS:
        tokens.pop()
    return "".join(tokens)


def display_family(name: str) -> str:
    """Return the plain family name behind a PDF font name.

    ``BCDEEE+Calibri-Bold`` and ``TimesNewRomanPSMT`` are how a PDF spells
    fonts; ``Calibri`` and ``Times New Roman`` are how a font picker does.
    """

    tokens = [
        token for token in _spaced(name).split() if token.lower() not in _IGNORED_TOKENS
    ]
    # "Roman" and "Narrow" are dropped from the matching key but belong to
    # the name a font picker expects: Times New Roman, Arial Narrow.
    while tokens and tokens[-1].lower() in _TRAILING_STYLE:
        tokens.pop()
    return " ".join(tokens) or "Helvetica"


def standard_font_code(font_name: str, flags: int) -> str:
    """Pick the standard font that comes closest to a run's own style."""

    monospaced = bool(flags & fitz.TEXT_FONT_MONOSPACED)
    serif = bool(flags & fitz.TEXT_FONT_SERIFED) and not monospaced
    return _STANDARD_FONTS[
        (serif, monospaced, is_bold(font_name, flags), is_italic(font_name, flags))
    ]


# --------------------------------------------------------------- extraction


def _span_records(page: fitz.Page) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for block in page.get_text("dict").get("blocks", ()):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", ()):
            direction = tuple(
                round(float(value), 3) for value in line.get("dir", _HORIZONTAL)
            )
            for span in line.get("spans", ()):
                text = str(span.get("text", ""))
                bbox = tuple(float(value) for value in span.get("bbox", ()))
                origin = tuple(float(value) for value in span.get("origin", ()))
                if len(bbox) != 4 or len(origin) != 2:
                    continue
                records.append(
                    {
                        "text": text,
                        "bbox": bbox,
                        "origin": origin,
                        "font": str(span.get("font", "")),
                        "size": float(span.get("size", 0.0)),
                        "flags": int(span.get("flags", 0)),
                        "color": int(span.get("color", 0)),
                        "ascender": float(span.get("ascender", 0.8)),
                        "descender": float(span.get("descender", -0.2)),
                        "horizontal": direction == _HORIZONTAL,
                    }
                )
    return records


def _invisible_origins(page: fitz.Page) -> set[tuple[float, float]]:
    """Locate glyphs that are drawn invisibly, such as an OCR text layer.

    Retyping them would change nothing on the page, so they must never be
    offered as editable: the user would see the scan stay exactly as it was.
    """

    origins: set[tuple[float, float]] = set()
    try:
        trace = page.get_texttrace()
    except (AttributeError, RuntimeError, ValueError):
        return origins
    for span in trace:
        invisible = (
            int(span.get("type", 0)) == 3 or float(span.get("opacity", 1.0)) <= 0.05
        )
        if not invisible:
            continue
        for char in span.get("chars", ()):
            try:
                point = char[2]
                origins.add((round(float(point[0]), 1), round(float(point[1]), 1)))
            except (IndexError, TypeError, ValueError):
                continue
    return origins


def _neighbourhoods(
    records: Sequence[dict[str, Any]],
) -> list[list[dict[str, Any]]]:
    """Group each run with the runs sharing its vertical band.

    Both the removal rectangle and the room measurement only ever care about
    runs that overlap vertically, and a dense page carries thousands of them:
    comparing every pair would stall the window on opening a page.
    """

    if not records:
        return []
    order = sorted(range(len(records)), key=lambda index: records[index]["bbox"][1])
    tops = [records[index]["bbox"][1] for index in order]
    tallest = max(record["bbox"][3] - record["bbox"][1] for record in records)
    neighbourhoods: list[list[dict[str, Any]]] = []
    for record in records:
        top, bottom = record["bbox"][1], record["bbox"][3]
        first = bisect_left(tops, top - tallest)
        last = bisect_right(tops, bottom)
        neighbourhoods.append(
            [
                records[order[position]]
                for position in range(first, last)
                if records[order[position]]["bbox"][3] > top
            ]
        )
    return neighbourhoods


def _removal_rect(
    record: dict[str, Any],
    obstacles: Sequence[dict[str, Any]],
) -> tuple[float, float, float, float] | None:
    """Shrink a run's box until redaction can only reach that run.

    MuPDF drops any glyph whose box intersects the rectangle, and span boxes
    span the full ascender-to-descender band of the font, so on tight leading
    the neighbouring lines are inside the box as well. Trimming against every
    other run keeps the deletion surgical; when nothing is left to trim to,
    the run is simply not editable.
    """

    left, top, right, bottom = record["bbox"]
    left += _CLEARANCE
    right -= _CLEARANCE
    baseline = record["origin"][1]
    for other in obstacles:
        if other is record:
            continue
        other_left, other_top, other_right, other_bottom = other["bbox"]
        if other_right <= left or other_left >= right:
            continue
        if other_bottom <= top or other_top >= bottom:
            continue
        other_baseline = other["origin"][1]
        if other_baseline < baseline - _BASELINE_TOLERANCE:
            top = max(top, other_bottom + _CLEARANCE)
        elif other_baseline > baseline + _BASELINE_TOLERANCE:
            bottom = min(bottom, other_top - _CLEARANCE)
        elif other["origin"][0] < record["origin"][0]:
            left = max(left, other_right + _CLEARANCE)
        else:
            right = min(right, other_left - _CLEARANCE)
    if right - left < 0.2 or bottom - top < 0.2:
        return None
    return (left, top, right, bottom)


def _available_width(
    record: dict[str, Any],
    records: Sequence[dict[str, Any]],
    page_right: float,
) -> float:
    """Return the room a replacement has before it collides with its line."""

    baseline = record["origin"][1]
    limit = page_right - _PAGE_MARGIN
    for other in records:
        if other is record:
            continue
        if abs(other["origin"][1] - baseline) > _BASELINE_TOLERANCE:
            continue
        if other["bbox"][0] < record["bbox"][2] - _CLEARANCE:
            continue
        limit = min(limit, other["bbox"][0])
    return max(0.0, limit - record["origin"][0])


def extract_editable_spans(page: fitz.Page) -> list[EditableSpan]:
    """Return every run of visible, horizontal text that can be retyped."""

    records = _span_records(page)
    invisible = _invisible_origins(page)
    neighbourhoods = _neighbourhoods(records)
    page_right = fitz.Rect(page.rect * page.derotation_matrix).x1
    spans: list[EditableSpan] = []
    for record, neighbours in zip(records, neighbourhoods, strict=True):
        if not record["horizontal"] or not record["text"].strip():
            continue
        origin = record["origin"]
        if (round(origin[0], 1), round(origin[1], 1)) in invisible:
            continue
        removal = _removal_rect(record, neighbours)
        if removal is None:
            continue
        spans.append(
            EditableSpan(
                index=len(spans),
                text=record["text"],
                rect=record["bbox"],
                removal_rect=removal,
                origin=origin,
                font_name=record["font"],
                font_size=record["size"],
                flags=record["flags"],
                color=tuple(fitz.sRGB_to_pdf(record["color"])),
                ascender=record["ascender"],
                descender=record["descender"],
                available_width=_available_width(record, neighbours, page_right),
            )
        )
    return spans


# ------------------------------------------------------------------- fonts


def embedded_font_buffer(
    document: fitz.Document,
    page: fitz.Page,
    font_name: str,
    flags: int = 0,
) -> bytes | None:
    """Return the bytes of the page font a run was typeset with.

    Matching is looser than it looks like it should be, for two reasons: the
    subset prefix of a partially embedded font (``ABCDEF+``) never appears in
    the name reported for a run, and the same font is routinely named after
    its PostScript name in one place and its family in the other -
    ``ArialMT`` against ``Arial Regular``. Weight and slant still have to
    agree, so a page holding both Arial and Arial Bold cannot swap them.
    """

    wanted = str(font_name or "")
    if not wanted:
        return None
    exact: list[int] = []
    related: list[int] = []
    for entry in page.get_fonts(full=True):
        xref, extension, basefont = entry[0], entry[1], entry[3]
        if extension in {"n/a", ""}:
            continue
        name = str(basefont).split("+")[-1]
        if name == wanted:
            exact.append(int(xref))
        elif (
            family_key(name) == family_key(wanted)
            and is_bold(name, 0) == is_bold(wanted, flags)
            and is_italic(name, 0) == is_italic(wanted, flags)
        ):
            related.append(int(xref))
    for xref in (*exact, *related):
        try:
            buffer = document.extract_font(xref)[3]
        except (RuntimeError, ValueError, TypeError):
            continue
        if buffer:
            return bytes(buffer)
    return None


def _font_directories() -> list[Path]:
    directories: list[Path] = []
    if sys.platform == "win32":
        directories.append(Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts")
        local = os.environ.get("LOCALAPPDATA")
        if local:
            directories.append(Path(local) / "Microsoft/Windows/Fonts")
    elif sys.platform == "darwin":
        directories.extend(
            [
                Path("/System/Library/Fonts"),
                Path("/Library/Fonts"),
                Path.home() / "Library/Fonts",
            ]
        )
    else:
        directories.extend(
            [
                Path("/usr/share/fonts"),
                Path("/usr/local/share/fonts"),
                Path.home() / ".local/share/fonts",
                Path.home() / ".fonts",
            ]
        )
    return [directory for directory in directories if directory.is_dir()]


@lru_cache(maxsize=1)
def system_font_index() -> dict[tuple[str, bool, bool], str]:
    """Map (family, bold, italic) to an installed font file, once per run.

    Reading a few hundred font files costs about a second, so the index is
    built on first need - which only happens when an embedded font cannot
    draw what the user typed - and then cached for the rest of the session.
    """

    index: dict[tuple[str, bool, bool], str] = {}
    inspected = 0
    for directory in _font_directories():
        try:
            candidates = sorted(directory.rglob("*"))
        except OSError:
            continue
        for path in candidates:
            if inspected >= _MAX_INDEXED_FONTS:
                return index
            if path.suffix.lower() not in {".ttf", ".otf"} or not path.is_file():
                continue
            inspected += 1
            try:
                font = fitz.Font(fontfile=str(path))
            except (RuntimeError, ValueError, TypeError, OSError):
                continue
            key = (family_key(font.name), bool(font.is_bold), bool(font.is_italic))
            index.setdefault(key, str(path))
    return index


def system_font_file(family: str, bold: bool, italic: bool) -> str | None:
    """Return an installed file for a family, relaxing style if need be."""

    index = system_font_index()
    key = family_key(family)
    if not key:
        return None
    for candidate in (
        (key, bold, italic),
        (key, bold, False),
        (key, False, italic),
        (key, False, False),
    ):
        path = index.get(candidate)
        if path:
            return path
    return None


def _missing_glyphs(font: fitz.Font, text: str) -> tuple[str, ...]:
    missing: list[str] = []
    for character in text:
        if character in "\r\n":
            continue
        try:
            available = bool(font.has_glyph(ord(character)))
        except (RuntimeError, ValueError, TypeError):
            available = False
        if not available and character not in missing:
            missing.append(character)
    return tuple(missing)


def _load_font(**kwargs: Any) -> fitz.Font | None:
    try:
        return fitz.Font(**kwargs)
    except (RuntimeError, ValueError, TypeError, OSError):
        return None


def resolve_font(
    text: str,
    *,
    font_name: str,
    flags: int,
    embedded: bytes | None,
) -> FontChoice:
    """Choose the closest font able to draw ``text`` for a given run.

    Fidelity first: the very font the PDF carries is kept whenever it holds a
    glyph for every character. Because embedded fonts are subsetted, typing a
    letter the document never used is enough to lose that, so the same family
    is then looked for among the installed fonts, and only if that fails does
    a standard font stand in.
    """

    bold = is_bold(font_name, flags)
    italic = is_italic(font_name, flags)
    if embedded:
        font = _load_font(fontbuffer=embedded)
        if font is not None and not _missing_glyphs(font, text):
            return FontChoice(
                kind="embedded",
                family=font_name or font.name,
                font=font,
                fontbuffer=embedded,
            )
    path = system_font_file(font_name, bold, italic)
    if path:
        font = _load_font(fontfile=path)
        if font is not None and not _missing_glyphs(font, text):
            return FontChoice(
                kind="system",
                family=font.name,
                font=font,
                fontfile=path,
            )
    code = standard_font_code(font_name, flags)
    font = _load_font(fontname=code)
    if font is None:  # pragma: no cover - the standard fonts are built in
        font = fitz.Font(fontname="helv")
    return FontChoice(
        kind="standard",
        family=_STANDARD_FAMILIES.get(code, "Helvetica"),
        font=font,
        base14=code,
        missing=_missing_glyphs(font, text),
    )


def register_font(page: fitz.Page, choice: FontChoice) -> str:
    """Make a choice usable as ``fontname`` and return the resource name."""

    if choice.kind == "standard" and choice.base14:
        return choice.base14
    seed = choice.fontfile or ""
    if choice.fontbuffer:
        seed = hashlib.sha1(choice.fontbuffer).hexdigest()
    alias = "psr" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:10]
    page.insert_font(
        fontname=alias,
        fontfile=choice.fontfile,
        fontbuffer=choice.fontbuffer,
    )
    return alias


def fitted_font_size(
    choice: FontChoice,
    text: str,
    font_size: float,
    available_width: float,
    *,
    minimum_ratio: float = 0.6,
) -> float:
    """Return the largest size, down to a floor, that keeps ``text`` in place.

    A PDF cannot push the rest of the line aside, so text that grew longer
    than its slot has to be condensed instead - or left to overflow, which is
    what the caller gets when even the floor is not enough.
    """

    if not text or available_width <= 0:
        return font_size
    size = float(font_size)
    floor = size * max(0.1, min(1.0, minimum_ratio))
    while size > floor:
        if choice.text_length(text, size) <= available_width:
            return size
        size -= 0.25
    return max(floor, 4.0)
