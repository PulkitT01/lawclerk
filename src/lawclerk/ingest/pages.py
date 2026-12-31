"""Read the pages of a PDF as text: sort each page, read it, check it, clean it (ADR 0005).

Crossed-out text is removed from a page before it is read. The PDF file itself never changes.

Docling reads digital pages, MinerU scans and formulas. Both are in the optional ``pdf`` extra
(``uv sync --extra pdf``) and are only imported when a page has to be read.
"""

import ctypes
import functools
import hashlib
import itertools
import logging
import re
import tempfile
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Final, Literal, NamedTuple

import pypdfium2
import pypdfium2.raw as pdfium_c
from pydantic import BaseModel, TypeAdapter

logger = logging.getLogger(__name__)

# A page with more hidden text than this is a scan. Its text is old, unreliable OCR.
MAX_HIDDEN: Final = 0.9

# A page with fewer characters and an image larger than this is a scan without text.
MIN_CHARS: Final = 50
MIN_IMAGE: Final = 0.05

# Words inside a larger image than this may be missing in Docling's text.
LARGE_IMAGE: Final = 0.3

RENDER_DPI: Final = 150  # of the page images for MinerU

# Fewer lines than this counting up by one are a list, not line numbers in the margin
MIN_MARGIN_NUMBERS: Final = 10

# A page lost text if more than this is missing
MAX_MISSING_CHARS: Final = 15
MAX_MISSING_SHARE: Final = 0.01

# A line that crosses out text, in points. Letters are 5 to 10 high
MAX_LINE_HEIGHT: Final = 2.5
MIN_LINE_LENGTH: Final = 2.0
MAX_DASH_LENGTH: Final = 12.0  # of a line that covers only punctuation, else it's a border
WHITE: Final = 240  # colours this bright can't be seen
# Of the letters it covers, a line must run through the middle of at least this many
MIN_LETTERS_HIT: Final = 0.8
LETTER_EDGE: Final = 0.12  # of a letter's height, top and bottom, isn't its middle
# A line may go on after the text for this many letter heights, or this share of its length
MAX_OVERHANG_HEIGHTS: Final = 2.5
MAX_OVERHANG_SHARE: Final = 0.3

LINE_NUMBER: Final = re.compile(r"\s*(\d+)(?=\s|$)")
PAGE_FOOTER: Final = re.compile(r"^[ \t]*Seite \d+(?: von \d+)?[ \t]*$", re.MULTILINE)
SOFT_HYPHEN: Final = re.compile(r"\u00ad\s*")
# "ge- prüft", but not "Haupt- und Nebenzeit"
SPLIT_WORD: Final = re.compile(
    r"(?<=[a-zäöüß])- +(?!(?:und|oder|bzw|sowie|als|bis|noch|wie|aber|statt|u)\b)(?=[a-zäöüß])"
)
# "2. Entgelte ........ 12"
CONTENTS_LINE: Final = re.compile(r"(?:\. ?){4,}\s*\d+\W*$")
EMBEDDED_IMAGE: Final = re.compile(r"!\[[^\]]*\]\(data:[^)]*\)")
HTML_TAG: Final = re.compile(r"</?[a-z][^>]*>")
STYLE_TAG: Final = re.compile(r"</?(?:small|span)\b[^>]*>")


class PageFacts(NamedTuple):
    """What the PDF itself says about a page, before any tool reads it."""

    text: str
    hidden_share: float  # of the text objects, how many are invisible
    image_share: float  # of the page, how much the largest image covers


class Line(NamedTuple):
    """A thin horizontal line on a page."""

    left: float
    right: float
    height: float


class Letter(NamedTuple):
    """A visible character of a page and where it is."""

    position: int  # in the text of the page
    char: str
    left: float
    bottom: float
    right: float
    top: float
    baseline: float
    font_height: float


class CrossedOut(NamedTuple):
    """The crossed-out characters of a page, by position, and the lines through them."""

    chars: set[int]
    lines: list[Line]


class DoclingPage(NamedTuple):
    """What Docling read on a page."""

    text: str  # Markdown, without contents lists
    content: str  # everything once, only to check for lost text
    has_formula: bool


class Page(BaseModel):
    """The final text of a page. It is empty if the page has none."""

    number: int
    text: str
    tool: Literal["docling", "mineru"]
    large_image: bool
    crossed_out: bool = False  # the default is for cache files from before this field


_CACHE_FORMAT: Final = TypeAdapter(list[Page])


def page_facts(page: Any) -> PageFacts:
    """Look up the text of a pypdfium2 page, how much of it is hidden, and its largest image."""
    width, height = page.get_size()
    hidden = texts = 0
    image_share = 0.0
    for item in page.get_objects(max_depth=3):
        if item.type == pdfium_c.FPDF_PAGEOBJ_TEXT:
            texts += 1
            mode = pdfium_c.FPDFTextObj_GetTextRenderMode(item.raw)
            hidden += mode == pdfium_c.FPDF_TEXTRENDERMODE_INVISIBLE
        elif item.type == pdfium_c.FPDF_PAGEOBJ_IMAGE:
            left, bottom, right, top = item.get_bounds()
            inside_width = max(0, min(right, width) - max(left, 0))
            inside_height = max(0, min(top, height) - max(bottom, 0))
            image_share = max(image_share, inside_width * inside_height / (width * height))
    text = page.get_textpage().get_text_range()
    return PageFacts(text, hidden / texts if texts else 0.0, image_share)


def needs_ocr(facts: PageFacts) -> bool:
    """Return whether the page is a scan, so its text has to be read from the image."""
    if facts.hidden_share > MAX_HIDDEN:
        return True
    return len("".join(facts.text.split())) < MIN_CHARS and facts.image_share > MIN_IMAGE


def path_boxes(path: Any) -> list[tuple[float, float, float, float]]:
    """Return the box around a pypdfium2 path, or if it is no line, around each part of it."""
    left, bottom, right, top = path.get_bounds()
    if top - bottom <= MAX_LINE_HEIGHT:
        return [(left, bottom, right, top)]
    matrix = path.get_matrix()
    parts: list[list[tuple[float, float]]] = []
    x, y = ctypes.c_float(), ctypes.c_float()
    for i in range(pdfium_c.FPDFPath_CountSegments(path.raw)):
        segment = pdfium_c.FPDFPath_GetPathSegment(path.raw, i)
        pdfium_c.FPDFPathSegment_GetPoint(segment, x, y)
        if pdfium_c.FPDFPathSegment_GetType(segment) == pdfium_c.FPDF_SEGMENT_MOVETO or not parts:
            parts.append([])
        parts[-1].append(matrix.on_point(x.value, y.value))
    boxes = []
    for part in parts:
        xs, ys = zip(*part, strict=True)
        boxes.append((min(xs), min(ys), max(xs), max(ys)))
    return boxes


def is_visible(path: Any) -> bool:
    """Return whether a pypdfium2 path is drawn in a colour that can be seen on white."""
    fill, stroke = ctypes.c_int(), ctypes.c_int()
    pdfium_c.FPDFPath_GetDrawMode(path.raw, fill, stroke)
    if not fill.value and not stroke.value:
        return False
    red, green, blue, alpha = (ctypes.c_uint() for _ in range(4))
    if fill.value:
        pdfium_c.FPDFPageObj_GetFillColor(path.raw, red, green, blue, alpha)
    else:
        pdfium_c.FPDFPageObj_GetStrokeColor(path.raw, red, green, blue, alpha)
    return alpha.value > 0 and min(red.value, green.value, blue.value) <= WHITE


def horizontal_lines(page: Any) -> list[Line]:
    """Return the thin horizontal lines of a pypdfium2 page. Some PDFs draw them as images."""
    lines: list[Line] = []
    for item in page.get_objects(max_depth=5):
        if item.type == pdfium_c.FPDF_PAGEOBJ_IMAGE:
            boxes = [item.get_bounds()]
        elif item.type == pdfium_c.FPDF_PAGEOBJ_PATH and is_visible(item):
            boxes = path_boxes(item)
        else:
            continue
        lines += [
            Line(left, right, (bottom + top) / 2)
            for left, bottom, right, top in boxes
            if top - bottom <= MAX_LINE_HEIGHT and right - left >= MIN_LINE_LENGTH
        ]
    return lines


def visible_letters(textpage: Any) -> list[Letter]:
    """Return the characters of a pypdfium2 text page, without spaces and hidden ones."""
    letters: list[Letter] = []
    x, baseline = ctypes.c_double(), ctypes.c_double()
    font_box = pdfium_c.FS_RECTF()
    for i in range(textpage.count_chars()):
        char = chr(pdfium_c.FPDFText_GetUnicode(textpage, i))
        text = pdfium_c.FPDFText_GetTextObject(textpage, i)
        if char <= " " or char.isspace() or not text:
            continue
        hidden = pdfium_c.FPDF_TEXTRENDERMODE_INVISIBLE
        if pdfium_c.FPDFTextObj_GetTextRenderMode(text) == hidden:
            continue
        pdfium_c.FPDFText_GetCharOrigin(textpage, i, x, baseline)
        pdfium_c.FPDFText_GetLooseCharBox(textpage, i, font_box)
        font_height = font_box.top - font_box.bottom
        left, bottom, right, top = textpage.get_charbox(i)
        letters.append(Letter(i, char, left, bottom, right, top, baseline.value, font_height))
    return letters


def letters_crossed_by(line: Line, letters: list[Letter]) -> list[Letter]:
    """Return the letters that line crosses out: none if it's an underline or a border."""
    covered = [
        letter
        for letter in letters
        if line.left - 0.5 <= (letter.left + letter.right) / 2 <= line.right + 0.5
        and 0.05 * letter.font_height < line.height - letter.baseline < 0.5 * letter.font_height
    ]
    if not covered:
        return []
    length = line.right - line.left
    words = [letter for letter in covered if letter.char.isalnum()]
    if words:
        hit = 0
        for letter in words:
            edge = LETTER_EDGE * (letter.top - letter.bottom)
            hit += letter.bottom + edge < line.height < letter.top - edge
        if hit < MIN_LETTERS_HIT * len(words):
            return []
    elif length > MAX_DASH_LENGTH:
        return []
    text_length = max(letter.right for letter in covered) - min(letter.left for letter in covered)
    letter_height = max(letter.top - letter.bottom for letter in words or covered)
    if length - text_length > max(
        MAX_OVERHANG_HEIGHTS * letter_height, MAX_OVERHANG_SHARE * length
    ):
        return []
    return covered


def find_crossed_out(page: Any) -> CrossedOut:
    """Find the crossed-out text of a pypdfium2 page. PDFs only store it as text and lines."""
    crossed = CrossedOut(set(), [])
    if lines := horizontal_lines(page):
        letters = visible_letters(page.get_textpage())
        for line in lines:
            if found := letters_crossed_by(line, letters):
                crossed.chars.update(letter.position for letter in found)
                crossed.lines.append(line)
    return crossed


def valid_text(page: Any, crossed: CrossedOut) -> str:
    """Return the text of a pypdfium2 page without its crossed-out characters."""
    textpage = page.get_textpage()
    kept = [i for i in range(textpage.count_chars()) if i not in crossed.chars]
    text = "".join(chr(pdfium_c.FPDFText_GetUnicode(textpage, i)) for i in kept)
    # pdfium stores a math letter as two halves
    return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def remove_crossed_out(pdf: Any, number: int, crossed: CrossedOut) -> Any:
    """Copy page number of a pypdfium2 PDF into a new PDF, without its crossed-out text.

    A piece of text that also holds valid letters is replaced by one piece for each of those,
    so the spacing stays the same.
    """
    copy = pypdfium2.PdfDocument.new()
    copy.import_pages(pdf, [number - 1])
    page = copy[0]
    textpage = page.get_textpage()
    pieces: dict[int | None, list[int]] = {}  # the characters of each piece of text, by its address
    for i in range(textpage.count_chars()):
        if text := pdfium_c.FPDFText_GetTextObject(textpage, i):
            pieces.setdefault(address(text), []).append(i)

    changes: list[tuple[int, Any, list[Any]]] = []
    for index in range(pdfium_c.FPDFPage_CountObjects(page)):
        text = pdfium_c.FPDFPage_GetObject(page, index)
        chars = pieces.get(address(text), [])
        if not crossed.chars.isdisjoint(chars):
            kept = [
                copy_letter(copy, textpage, text, i, char)
                for i in chars
                if i not in crossed.chars and (char := character(textpage, i))
            ]
            changes.append((index, text, kept))
    textpage.close()
    # From the last to the first, so the positions before stay right. The order matters:
    # letters at the end of the page would be joined to the wrong words
    for index, text, kept in reversed(changes):
        pdfium_c.FPDFPage_RemoveObject(page, text)
        for letter in reversed(kept):
            pdfium_c.FPDFPage_InsertObjectAtIndex(page, letter, index)
    for line in crossed.lines:  # it may be part of a larger drawing, so cover it in white
        cover = pdfium_c.FPDFPageObj_CreateNewRect(
            line.left - 0.5, line.height - 1.5, line.right - line.left + 1, 3
        )
        pdfium_c.FPDFPageObj_SetFillColor(cover, 255, 255, 255, 255)
        pdfium_c.FPDFPath_SetDrawMode(cover, pdfium_c.FPDF_FILLMODE_WINDING, 0)
        pdfium_c.FPDFPage_InsertObject(page, cover)
    page.gen_content()
    return copy


def address(item: Any) -> int | None:
    """Return the address of a pdfium object, to recognise it again."""
    return ctypes.cast(item, ctypes.c_void_p).value


def character(textpage: Any, position: int) -> str:
    """Return a character of a pypdfium2 text page, or nothing if it is a control code."""
    if pdfium_c.FPDFText_IsHyphen(textpage, position) == 1:
        return "-"  # at the end of a line, where pdfium returns a control code for it
    char = chr(pdfium_c.FPDFText_GetUnicode(textpage, position))
    return char if char >= " " else ""


def copy_letter(pdf: Any, textpage: Any, old: Any, position: int, char: str) -> Any:
    """Make a new piece of text from one letter of an old one, at the same place."""
    size, x, y = ctypes.c_float(), ctypes.c_double(), ctypes.c_double()
    matrix = pdfium_c.FS_MATRIX()
    pdfium_c.FPDFTextObj_GetFontSize(old, size)
    pdfium_c.FPDFPageObj_GetMatrix(old, matrix)
    pdfium_c.FPDFText_GetCharOrigin(textpage, position, x, y)
    matrix.e, matrix.f = x.value, y.value
    new = pdfium_c.FPDFPageObj_CreateTextObj(pdf, pdfium_c.FPDFTextObj_GetFont(old), size)
    pdfium_c.FPDFText_SetText(new, (ctypes.c_ushort * 2)(ord(char)))  # ends with a zero
    pdfium_c.FPDFPageObj_SetMatrix(new, matrix)
    return new


def own_text(raw: str) -> str:
    """Return the PDF's own text without line numbers in the margin and page footers.

    Docling leaves those out too, so they must not count as lost.
    """
    # pdfium writes U+FFFE for a hyphen at the end of a line, and no line break
    lines = raw.replace("\r\n", "\n").replace("\ufffe", "\n").split("\n")
    numbers = [
        (i, int(match[1])) for i, line in enumerate(lines) if (match := LINE_NUMBER.match(line))
    ]
    margin: set[int] = set()
    for (i, number), (following, next_number) in itertools.pairwise(numbers):
        if next_number == number + 1:
            margin |= {i, following}
    if len(margin) >= MIN_MARGIN_NUMBERS:
        lines = [
            LINE_NUMBER.sub("", line, count=1) if i in margin else line
            for i, line in enumerate(lines)
        ]
    return PAGE_FOOTER.sub("", "\n".join(lines))


def count_chars(text: str) -> Counter[str]:
    """Count the letters and digits of text, ignoring case."""
    return Counter(char for char in text.lower() if char.isalnum())


def missing_chars(expected: str, actual: str) -> int:
    """Return how many letters and digits of expected are not in actual, in any order."""
    return (count_chars(expected) - count_chars(actual)).total()


def lost_text(expected: str, actual: str) -> bool:
    """Return whether too much of expected is missing in actual."""
    missing = missing_chars(expected, actual)
    total = count_chars(expected).total()
    return missing > MAX_MISSING_CHARS and missing > MAX_MISSING_SHARE * total


def join_hyphens(text: str) -> str:
    """Join words that were split at a line break."""
    return SPLIT_WORD.sub("", SOFT_HYPHEN.sub("", text))


def drop_contents(text: str) -> str:
    """Remove the lines of a contents list: dots, then a page number."""
    return "\n".join(line for line in text.split("\n") if not CONTENTS_LINE.search(line))


def clean_mineru(markdown: str) -> str:
    """Remove the images MinerU embeds as text, and its style tags but not what is in them."""
    return STYLE_TAG.sub("", EMBEDDED_IMAGE.sub("", markdown))


@functools.cache
def load_docling() -> Any:
    """Load Docling once, without its own OCR (models are downloaded on first use)."""
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions
    from docling.document_converter import DocumentConverter, PdfFormatOption

    logging.getLogger("docling").setLevel(logging.WARNING)  # else four lines per page
    options = PdfFormatOption(pipeline_options=PdfPipelineOptions(do_ocr=False))
    return DocumentConverter(format_options={InputFormat.PDF: options})


def items_content(items: Iterable[Any]) -> str:
    """Return the text of Docling's items, with list numbers and every table cell once.

    Docling's Markdown repeats merged cells, which would hide lost text.
    """
    parts: list[str] = []
    for item in items:
        if hasattr(item, "data"):
            parts += [cell.text for cell in item.data.table_cells]
        elif hasattr(item, "text"):
            parts += [getattr(item, "marker", ""), item.orig or item.text]
    return " ".join(part for part in parts if part)


def docling_page(document: Any) -> DoclingPage:
    """Take the text of a one-page Docling document, with its header and footer."""
    from docling_core.types.doc.common.content_layer import ContentLayer
    from docling_core.types.doc.labels import DocItemLabel

    layers = {ContentLayer.BODY, ContentLayer.FURNITURE}
    items = [
        item
        for item, _ in document.iterate_items(
            included_content_layers=layers, traverse_pictures=True
        )
    ]
    text = document.export_to_markdown(
        labels=set(DocItemLabel) - {DocItemLabel.DOCUMENT_INDEX},
        included_content_layers=layers,
        traverse_pictures=True,
        escape_underscores=False,
        escape_html=False,
        image_placeholder="",
        compact_tables=True,
    )
    has_formula = any(item.label == DocItemLabel.FORMULA for item in items)
    return DoclingPage(text, items_content(items), has_formula)


def read_docling(path: Path, number: int) -> DoclingPage:
    """Read one page of a PDF with Docling, alone, so no paragraph runs over a page break."""
    return docling_page(load_docling().convert(path, page_range=(number, number)).document)


def read_mineru(page: Any) -> str:
    """Read an image of a pypdfium2 page with MinerU (1.3 GB, downloaded on first use)."""
    from mineru import parse

    with tempfile.TemporaryDirectory() as folder:
        image = Path(folder) / "page.png"
        page.render(scale=RENDER_DPI / 72).to_pil().save(image)
        return clean_mineru(parse(image, tier="standard").markdown())


def read_page(path: Path, number: int, page: Any, *, crossed_out: bool = False) -> Page:
    """Read page number of the PDF at path; page is the same page in pypdfium2.

    A page that had crossed-out text is no scan. If only an image is left, that is mostly a
    deleted diagram, and MinerU would read it as valid text.
    """
    facts = page_facts(page)
    tool: Literal["docling", "mineru"] = "mineru"
    if needs_ocr(facts) and not crossed_out:
        text = read_mineru(page)
    else:
        docling = read_docling(path, number)
        expected = own_text(facts.text)
        if docling.has_formula:
            text = read_mineru(page)
        else:
            text, tool = docling.text, "docling"
            if lost_text(expected, docling.content):
                other = read_mineru(page)
                missing = missing_chars(expected, HTML_TAG.sub("", other))
                if missing < missing_chars(expected, docling.content):
                    text, tool = other, "mineru"

    text = drop_contents(join_hyphens(text)).strip()
    if not any(char.isalpha() for char in PAGE_FOOTER.sub("", text)):
        text = ""  # nothing left but a page number
    large_image = tool == "docling" and facts.image_share > LARGE_IMAGE
    return Page(
        number=number, text=text, tool=tool, large_image=large_image, crossed_out=crossed_out
    )


def read_crossed_out_page(path: Path, number: int, pdf: Any, crossed: CrossedOut) -> Page:
    """Read a page without its crossed-out text; pdf is the PDF at path in pypdfium2."""
    with (
        remove_crossed_out(pdf, number, crossed) as cleaned,
        tempfile.TemporaryDirectory() as folder,
    ):
        if lost_text(valid_text(pdf[number - 1], crossed), page_facts(cleaned[0]).text):
            logger.warning("%s page %d: crossed-out text is still in it", path.name, number)
            return read_page(path, number, pdf[number - 1], crossed_out=True)
        file = Path(folder) / path.name
        cleaned.save(file)
        page = read_page(file, 1, cleaned[0], crossed_out=True)
        return page.model_copy(update={"number": number})


def read_pdf(path: Path) -> list[Page]:
    """Read every page of a PDF."""
    result: list[Page] = []
    with pypdfium2.PdfDocument(path) as pdf:
        for number, page in enumerate(pdf, start=1):
            crossed = find_crossed_out(page)
            if crossed.chars:
                result.append(read_crossed_out_page(path, number, pdf, crossed))
            else:
                result.append(read_page(path, number, page))
    return result


def cached_pages(path: Path, cache_dir: Path) -> list[Page]:
    """Return the pages of a PDF, from cache_dir if a PDF with the same content was read before.

    shortcut: the cache doesn't notice changed rules, delete the folder after changing them.
    """
    cache = cache_dir / f"{hashlib.sha256(path.read_bytes()).hexdigest()}.json"
    if cache.exists():
        return _CACHE_FORMAT.validate_json(cache.read_bytes())
    logger.info("Reading %s", path.name)
    pages = read_pdf(path)
    cache_dir.mkdir(parents=True, exist_ok=True)
    unfinished = cache.with_suffix(".tmp")  # so a stopped run leaves no half file
    unfinished.write_bytes(_CACHE_FORMAT.dump_json(pages, indent=2))
    unfinished.replace(cache)
    return pages
