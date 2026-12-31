import ctypes
import io
import json
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pypdfium2
import pypdfium2.raw as pdfium_c
import pytest

from lawclerk.ingest import pages
from lawclerk.ingest.pages import DoclingPage, Page, PageFacts


def make_pdf(text: str = "", *, hidden: bool = False, image: float = 0.0) -> bytes:
    """A one-page PDF with a line of text and an image over this share of the page."""
    pdf = pypdfium2.PdfDocument.new()
    page = pdf.new_page(200, 200)
    if image:
        picture = pypdfium2.PdfImage.new(pdf)
        picture.set_bitmap(pypdfium2.PdfBitmap.new_native(1, 1, pdfium_c.FPDFBitmap_Gray))
        picture.set_matrix(pypdfium2.PdfMatrix().scale(200, 200 * image))
        page.insert_obj(picture)
    if text:
        line = pdfium_c.FPDFPageObj_NewTextObj(pdf, b"Helvetica", 12.0)
        encoded = ctypes.create_string_buffer((text + "\0").encode("utf-16-le"))
        pdfium_c.FPDFText_SetText(line, ctypes.cast(encoded, pdfium_c.FPDF_WIDESTRING))
        if hidden:
            invisible = pdfium_c.FPDF_TEXTRENDERMODE_INVISIBLE
            pdfium_c.FPDFTextObj_SetTextRenderMode(line, invisible)
        pdfium_c.FPDFPageObj_Transform(line, 1, 0, 0, 1, 10, 100)
        pdfium_c.FPDFPage_InsertObject(page, line)
    page.gen_content()
    buffer = io.BytesIO()
    pdf.save(buffer)
    return buffer.getvalue()


# --- sorting ---


def test_page_facts_reads_visible_text() -> None:
    page = pypdfium2.PdfDocument(make_pdf("Hello"))[0]
    assert pages.page_facts(page) == PageFacts("Hello", hidden_share=0.0, image_share=0.0)


def test_page_facts_sees_hidden_text_behind_an_image() -> None:
    page = pypdfium2.PdfDocument(make_pdf("Hidden", hidden=True, image=1.0))[0]
    assert pages.page_facts(page) == PageFacts("Hidden", hidden_share=1.0, image_share=1.0)


@pytest.mark.parametrize(
    ("facts", "expected"),
    [
        (PageFacts("a" * 500, hidden_share=0.91, image_share=1.0), True),
        (PageFacts("a" * 50, hidden_share=0.9, image_share=1.0), False),
        (PageFacts("a" * 49, hidden_share=0.0, image_share=0.06), True),
        (PageFacts("a " * 49, hidden_share=0.0, image_share=0.06), True),  # spaces don't count
        (PageFacts("a" * 49, hidden_share=0.0, image_share=0.05), False),
        (PageFacts("", hidden_share=0.0, image_share=0.0), False),
    ],
)
def test_needs_ocr(facts: PageFacts, expected: bool) -> None:
    assert pages.needs_ocr(facts) is expected


# --- crossed-out text ---


def add_text(pdf: Any, text: str, x: float, y: float, *, hidden: bool = False) -> None:
    """Write text on the first page of pdf, starting at x and y."""
    line = pdfium_c.FPDFPageObj_NewTextObj(pdf, b"Helvetica", 12.0)
    encoded = ctypes.create_string_buffer((text + "\0").encode("utf-16-le"))
    pdfium_c.FPDFText_SetText(line, ctypes.cast(encoded, pdfium_c.FPDF_WIDESTRING))
    if hidden:
        pdfium_c.FPDFTextObj_SetTextRenderMode(line, pdfium_c.FPDF_TEXTRENDERMODE_INVISIBLE)
    pdfium_c.FPDFPageObj_Transform(line, 1, 0, 0, 1, x, y)
    page = pdf[0]
    pdfium_c.FPDFPage_InsertObject(page, line)
    page.gen_content()


def add_box(pdf: Any, x: float, y: float, width: float, height: float, *, grey: int = 0) -> None:
    """Draw a filled box on the first page of pdf. A flat one is a line."""
    box = pdfium_c.FPDFPageObj_CreateNewRect(x, y, width, height)
    pdfium_c.FPDFPageObj_SetFillColor(box, grey, grey, grey, 255)
    pdfium_c.FPDFPath_SetDrawMode(box, pdfium_c.FPDF_FILLMODE_WINDING, 0)
    page = pdf[0]
    pdfium_c.FPDFPage_InsertObject(page, box)
    page.gen_content()


def text_pdf(*texts: str, hidden: bool = False) -> Any:
    """A one-page PDF with each text on its own line, the first at a height of 700."""
    pdf = pypdfium2.PdfDocument.new()
    pdf.new_page(600, 800)
    for i, text in enumerate(texts):
        add_text(pdf, text, 50, 700 - 30 * i, hidden=hidden)
    return pdf


def cross_out(pdf: Any, text: str, *, above: float = 3.0, longer: float = 0.0) -> None:
    """Draw a thin line this far above the baseline of text, and this much longer than it."""
    textpage = pdf[0].get_textpage()
    start = textpage.get_text_range().index(text)
    left = textpage.get_charbox(start)[0]
    right = textpage.get_charbox(start + len(text) - 1)[2]
    baseline = 700 - 30 * textpage.get_text_range()[:start].count("\n")
    add_box(pdf, left, baseline + above, right - left + longer, 0.6)


def crossed_text(pdf: Any) -> str:
    text = pdf[0].get_textpage().get_text_range()
    return "".join(text[i] for i in sorted(pages.find_crossed_out(pdf[0]).chars))


def test_find_crossed_out_finds_only_the_letters_under_the_line() -> None:
    pdf = text_pdf("bis 12:00 Uhr", "bis 11:00 Uhr")
    cross_out(pdf, "12:00")
    assert crossed_text(pdf) == "12:00"


def test_find_crossed_out_finds_a_line_inside_a_larger_drawing() -> None:
    pdf = text_pdf("alte Regel")
    drawing = pdfium_c.FPDFPageObj_CreateNewPath(50, 703)
    pdfium_c.FPDFPath_LineTo(drawing, 105, 703)
    pdfium_c.FPDFPath_MoveTo(drawing, 50, 400)
    pdfium_c.FPDFPath_LineTo(drawing, 50, 300)
    pdfium_c.FPDFPath_SetDrawMode(drawing, 0, True)
    page = pdf[0]
    pdfium_c.FPDFPage_InsertObject(page, drawing)
    page.gen_content()
    assert crossed_text(pdf) == "alteRegel"


@pytest.mark.parametrize(
    ("above", "longer"),
    [
        (-1.5, 0.0),  # underlined
        (-1.5, 400.0),  # table border below the text
        (10.0, 0.0),  # table border above the text
        (3.0, 400.0),  # a line that goes on far beyond the text
    ],
)
def test_find_crossed_out_ignores_other_lines(above: float, longer: float) -> None:
    pdf = text_pdf("gilt weiter")
    cross_out(pdf, "gilt weiter", above=above, longer=longer)
    assert crossed_text(pdf) == ""


def test_find_crossed_out_ignores_a_fraction_bar() -> None:
    pdf = text_pdf("Kosten")
    add_text(pdf, "Menge", 50, 686)
    add_box(pdf, 50, 697, 40, 0.6)
    assert crossed_text(pdf) == ""


def test_find_crossed_out_ignores_white_lines_and_hidden_text() -> None:
    pdf = text_pdf("gilt weiter")
    add_box(pdf, 50, 703, 55, 0.6, grey=255)
    assert crossed_text(pdf) == ""
    scan = text_pdf("gilt weiter", hidden=True)
    cross_out(scan, "gilt weiter")
    assert crossed_text(scan) == ""


def remove(pdf: Any) -> Any:
    """The first page after pages.remove_crossed_out, saved and opened again."""
    buffer = io.BytesIO()
    pages.remove_crossed_out(pdf, 1, pages.find_crossed_out(pdf[0])).save(buffer)
    return pypdfium2.PdfDocument(buffer.getvalue())[0]


def test_remove_crossed_out_splits_a_text_and_keeps_its_valid_words_in_place() -> None:
    pdf = text_pdf("Frist bis 12:00 Uhr am Folgetag")
    cross_out(pdf, "12:00")
    before = pdf[0].get_textpage()
    after = remove(pdf).get_textpage()
    assert after.get_text_range().split() == ["Frist", "bis", "Uhr", "am", "Folgetag"]
    old, new = (text.get_text_range().index("Folgetag") for text in (before, after))
    assert after.get_charbox(new) == pytest.approx(before.get_charbox(old), abs=0.1)
    assert "12:00" in before.get_text_range()  # the PDF itself doesn't change


def test_remove_crossed_out_keeps_the_order_of_the_text() -> None:
    pdf = text_pdf("alte neue Regel", "zweite Zeile")
    cross_out(pdf, "alte")
    text = remove(pdf).get_textpage().get_text_range()
    assert text.split() == ["neue", "Regel", "zweite", "Zeile"]


def test_remove_crossed_out_keeps_spaces_and_hyphens_at_the_end_of_a_line() -> None:
    pdf = text_pdf("alte neue Netz-", "betreiber")
    cross_out(pdf, "alte")
    # pdfium writes U+FFFE for a hyphen at the end of a line, and no line break
    assert remove(pdf).get_textpage().get_text_range().strip() == "neue Netz\ufffebetreiber"


def test_character_drops_control_codes_but_not_a_hyphen(monkeypatch: pytest.MonkeyPatch) -> None:
    codes = [ord("a"), 10, ord(" "), 2]
    monkeypatch.setattr(pdfium_c, "FPDFText_GetUnicode", lambda _, i: codes[i])
    monkeypatch.setattr(pdfium_c, "FPDFText_IsHyphen", lambda _, i: int(codes[i] == 2))
    found = [pages.character(None, i) for i in range(len(codes))]
    assert found == ["a", "", " ", "-"]


def test_remove_crossed_out_keeps_other_text_and_covers_the_line() -> None:
    pdf = text_pdf("alte Regel", "neue Regel")
    cross_out(pdf, "alte Regel")
    page = remove(pdf)
    assert page.get_textpage().get_text_range() == "neue Regel"
    image = page.render(grayscale=True)  # one byte per pixel
    around_old_text = bytes(image.buffer)[80 * image.stride : 110 * image.stride]
    assert set(around_old_text) == {255}


# --- lost text ---


def test_own_text_drops_margin_line_numbers() -> None:
    raw = "\r\n".join(f"{number} Absatz {number}" for number in range(325, 337))
    assert pages.own_text(raw) == "\n".join(f" Absatz {number}" for number in range(325, 337))


def test_own_text_finds_line_numbers_after_a_split_word() -> None:
    # pdfium writes U+FFFE for a hyphen at the end of a line, and no line break
    raw = "\ufffe".join(f"{number} Netz" for number in range(325, 337))
    assert pages.own_text(raw) == "\n".join([" Netz"] * 12)


def test_own_text_keeps_a_short_numbered_list() -> None:
    raw = "\n".join(f"{number} Punkt" for number in range(1, 10))
    assert pages.own_text(raw) == raw


def test_own_text_drops_page_footers() -> None:
    raw = "Seite 5\nsiehe Seite 5\n Seite 64 von 292 "
    assert pages.own_text(raw).split("\n") == ["", "siehe Seite 5", ""]


def test_missing_chars_ignores_spaces_hyphens_and_case() -> None:
    assert pages.missing_chars("Netz-\nbetreiber", "netzbetreiber") == 0
    assert pages.missing_chars("Netzbetreiber", "Netz") == 9


@pytest.mark.parametrize(
    ("missing", "total", "expected"),
    [(15, 100, False), (16, 100, True), (16, 1600, False), (17, 1600, True)],
)
def test_lost_text(missing: int, total: int, expected: bool) -> None:
    assert pages.lost_text("a" * total, "a" * (total - missing)) is expected


# --- cleaning ---


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("ge- prüft", "geprüft"),
        ("Festle\u00ad gung", "Festlegung"),
        ("Haupt- und Nebenzeit", "Haupt- und Nebenzeit"),
        ("BK- Vertrag", "BK- Vertrag"),
        ("Use- Case", "Use- Case"),
    ],
)
def test_join_hyphens(text: str, expected: str) -> None:
    assert pages.join_hyphens(text) == expected


def test_drop_contents_keeps_legal_text() -> None:
    text = (
        "Der Vertrag gilt ab dem 1.1.2020\n"
        "- 1. Pflichten des VNB....4\n"
        "2. Entgelte . . . . . . 12\n"
        "| 3. Haftung ........ 15 |\n"
        "Ende"
    )
    assert pages.drop_contents(text) == "Der Vertrag gilt ab dem 1.1.2020\nEnde"


def test_clean_mineru_keeps_footnotes_and_tables() -> None:
    markdown = (
        "Text\n\n![](data:image/png;base64,iVBORw0KGgo=)\n\n"
        '<small>1 Fußnote</small> <span class="x">Rand</span>\n\n'
        "<table><tr><td>a</td></tr></table>"
    )
    assert pages.clean_mineru(markdown) == (
        "Text\n\n\n\n1 Fußnote Rand\n\n<table><tr><td>a</td></tr></table>"
    )


# --- reading a page ---


@pytest.fixture
def pdf(tmp_path: Path) -> Callable[..., Path]:
    """Save a one-page PDF from make_pdf and return its path."""

    def save(text: str = "", **options: Any) -> Path:
        path = tmp_path / "ruling.pdf"
        path.write_bytes(make_pdf(text, **options))
        return path

    return save


class FakeTools:
    """Stands in for Docling and MinerU and remembers which of them read a page."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[str] = []
        self.seen: list[str] = []  # the text on each page they were given
        self.docling = DoclingPage("docling text", content="", has_formula=False)
        self.mineru = "mineru text"
        monkeypatch.setattr(pages, "read_docling", self.read_docling)
        monkeypatch.setattr(pages, "read_mineru", self.read_mineru)

    def read_docling(self, path: Path, number: int) -> DoclingPage:
        self.calls.append(f"docling {path.name} {number}")
        with pypdfium2.PdfDocument(path) as pdf:
            self.seen.append(pdf[number - 1].get_textpage().get_text_range())
        return self.docling

    def read_mineru(self, page: Any) -> str:
        self.calls.append("mineru")
        self.seen.append(page.get_textpage().get_text_range())
        return self.mineru

    def set_docling(self, text: str, content: str | None = None, formula: bool = False) -> None:
        self.docling = DoclingPage(text, content if content is not None else text, formula)


@pytest.fixture
def tools(monkeypatch: pytest.MonkeyPatch) -> FakeTools:
    return FakeTools(monkeypatch)


TEXT = "Der Netzbetreiber muss die Anlage an das Netz anschliessen und den Strom abnehmen."


def read(path: Path) -> Page:
    (page,) = pages.read_pdf(path)
    return page


def test_scanned_page_goes_to_mineru_only(pdf: Callable[..., Path], tools: FakeTools) -> None:
    page = read(pdf(TEXT, hidden=True, image=1.0))
    assert page == Page(number=1, text="mineru text", tool="mineru", large_image=False)
    assert tools.calls == ["mineru"]


@pytest.mark.parametrize(("image", "large"), [(0.0, False), (0.25, False), (0.5, True)])
def test_digital_page_goes_to_docling_only(
    pdf: Callable[..., Path], tools: FakeTools, image: float, large: bool
) -> None:
    tools.set_docling(TEXT)
    page = read(pdf(TEXT, image=image))
    assert page == Page(number=1, text=TEXT, tool="docling", large_image=large)
    assert tools.calls == ["docling ruling.pdf 1"]


def test_formula_page_uses_mineru(pdf: Callable[..., Path], tools: FakeTools) -> None:
    tools.set_docling(TEXT, formula=True)
    page = read(pdf(TEXT))
    assert (page.text, page.tool) == ("mineru text", "mineru")
    assert len(tools.calls) == 2


@pytest.mark.parametrize(
    ("mineru", "tool"),
    [
        (TEXT, "mineru"),
        (TEXT[:20], "docling"),
        (TEXT[:40], "docling"),  # both lost the same
        # The letters of HTML tags must not make up for lost ones
        (f"<table><tr><td>{TEXT[:20]}</td></tr></table>" * 2, "docling"),
    ],
)
def test_lost_text_keeps_the_version_that_lost_less(
    pdf: Callable[..., Path], tools: FakeTools, mineru: str, tool: str
) -> None:
    tools.set_docling(TEXT[:40])
    tools.mineru = mineru
    assert read(pdf(TEXT)).tool == tool
    assert tools.calls == ["docling ruling.pdf 1", "mineru"]


def test_contents_list_is_not_counted_as_lost(pdf: Callable[..., Path], tools: FakeTools) -> None:
    tools.set_docling("Inhalt", content=TEXT)
    page = read(pdf(TEXT))
    assert (page.text, page.tool) == ("Inhalt", "docling")


@pytest.mark.parametrize("footer", ["Seite 2 von 115", "- 2 -"])
def test_page_with_only_a_footer_left_is_empty(
    pdf: Callable[..., Path], tools: FakeTools, footer: str
) -> None:
    tools.set_docling(f"1. Pflichten ........ 4\n\n{footer}", content=TEXT)
    assert read(pdf(TEXT)).text == ""


def test_tools_only_see_what_is_not_crossed_out(tmp_path: Path, tools: FakeTools) -> None:
    pdf = text_pdf("alte Regel", TEXT)
    cross_out(pdf, "alte Regel")
    pdf.save(tmp_path / "ruling.pdf")
    tools.set_docling(TEXT, formula=True)  # so MinerU reads it too
    page = read(tmp_path / "ruling.pdf")
    assert page == Page(
        number=1, text="mineru text", tool="mineru", large_image=False, crossed_out=True
    )
    assert tools.seen == [TEXT, TEXT]


def test_crossed_out_page_keeps_its_page_number(tmp_path: Path, tools: FakeTools) -> None:
    pdf = text_pdf(TEXT, "alte Regel")
    cross_out(pdf, "alte Regel")
    pdf.import_pages(text_pdf(TEXT), index=0)
    pdf.save(tmp_path / "ruling.pdf")
    tools.set_docling(TEXT)
    first, second = pages.read_pdf(tmp_path / "ruling.pdf")
    assert (first.number, first.crossed_out) == (1, False)
    assert (second.number, second.crossed_out) == (2, True)
    assert tools.calls[0] == "docling ruling.pdf 1"  # a page without crossed-out text as it is


def test_image_next_to_crossed_out_text_is_not_read(tmp_path: Path, tools: FakeTools) -> None:
    # The image is mostly a deleted diagram. MinerU would read it as valid text
    pdf = pypdfium2.PdfDocument(make_pdf(image=0.4))
    add_text(pdf, "alt", 10, 150)
    left, _, right, _ = pdf[0].get_textpage().get_charbox(0)
    add_box(pdf, left, 153, right - left + 10, 0.6)
    pdf.save(tmp_path / "ruling.pdf")
    tools.set_docling("")
    page = read(tmp_path / "ruling.pdf")
    assert (page.text, page.crossed_out) == ("", True)
    assert "mineru" not in tools.calls


def test_page_is_read_unchanged_if_removal_loses_valid_text(
    tmp_path: Path,
    tools: FakeTools,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    pdf = text_pdf("alte Regel", TEXT)
    cross_out(pdf, "alte Regel")
    pdf.save(tmp_path / "ruling.pdf")
    monkeypatch.setattr(pages, "remove_crossed_out", lambda *_: text_pdf(TEXT[:40]))
    tools.set_docling(f"alte Regel {TEXT}")
    page = read(tmp_path / "ruling.pdf")
    assert (page.text, page.crossed_out) == (f"alte Regel {TEXT}", True)
    assert tools.calls == ["docling ruling.pdf 1"]
    assert "ruling.pdf page 1" in caplog.text


def test_items_content_counts_a_merged_cell_once() -> None:
    cells = [SimpleNamespace(text="merged"), SimpleNamespace(text="other")]
    items = [
        SimpleNamespace(data=SimpleNamespace(table_cells=cells)),
        SimpleNamespace(text="Punkt", orig="Punkt", marker="1."),
        SimpleNamespace(text="", orig="a = b"),  # Docling keeps the text of a formula in orig
        SimpleNamespace(),  # a picture or a group has no text
    ]
    assert pages.items_content(items) == "merged other 1. Punkt a = b"


def test_docling_page_leaves_the_contents_list_out_of_the_text_only() -> None:
    # Runs only with the pdf extra; needs no model
    doc = pytest.importorskip("docling_core.types.doc")
    document = doc.DoclingDocument(name="x")
    for label in ("table", "document_index"):
        cell = doc.TableCell(
            text=label,
            start_row_offset_idx=0,
            end_row_offset_idx=1,
            start_col_offset_idx=0,
            end_col_offset_idx=2,
            col_span=2,
        )
        data = doc.TableData(num_rows=1, num_cols=2, table_cells=[cell])
        document.add_table(data=data, label=doc.DocItemLabel(label))
    document.add_text(label=doc.DocItemLabel.TEXT, text="a_b < c")
    document.add_text(
        label=doc.DocItemLabel.PAGE_FOOTER, text="Seite 5", content_layer=doc.ContentLayer.FURNITURE
    )
    page = pages.docling_page(document)
    assert page.content == "table document_index a_b < c Seite 5"
    assert page.text.count("table") == 2  # Markdown repeats the merged cell
    assert "document_index" not in page.text
    assert "a_b < c" in page.text and "Seite 5" in page.text
    assert not page.has_formula
    document.add_text(label=doc.DocItemLabel.FORMULA, text="", orig="x = y")
    assert pages.docling_page(document).has_formula


def test_load_docling_switches_its_ocr_off() -> None:
    # Runs only with the pdf extra; needs no model
    base = pytest.importorskip("docling.datamodel.base_models")
    converter = pages.load_docling()
    assert converter is pages.load_docling()
    options = converter.format_to_options[base.InputFormat.PDF].pipeline_options
    assert not options.do_ocr
    assert options.do_table_structure


def test_read_docling_converts_only_the_asked_page(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Path, tuple[int, int]]] = []

    class FakeConverter:
        def convert(self, path: Path, *, page_range: tuple[int, int]) -> Any:
            calls.append((path, page_range))
            return SimpleNamespace(document="document")

    monkeypatch.setattr(pages, "load_docling", FakeConverter)
    monkeypatch.setattr(pages, "docling_page", lambda document: DoclingPage(document, "", False))
    assert pages.read_docling(Path("a.pdf"), 7).text == "document"
    assert calls == [(Path("a.pdf"), (7, 7))]


def test_read_mineru_reads_an_image_of_the_page(monkeypatch: pytest.MonkeyPatch) -> None:
    scales: list[float] = []

    class FakePage:
        def render(self, scale: float) -> Any:
            scales.append(scale)
            image = SimpleNamespace(save=lambda path: Path(path).write_bytes(b"image"))
            return SimpleNamespace(to_pil=lambda: image)

    def parse(path: Path, *, tier: str) -> Any:
        assert path.read_bytes() == b"image"
        return SimpleNamespace(markdown=lambda: f"<small>{tier}</small>")

    mineru = ModuleType("mineru")
    monkeypatch.setattr(mineru, "parse", parse, raising=False)
    monkeypatch.setitem(sys.modules, "mineru", mineru)
    assert pages.read_mineru(FakePage()) == "standard"
    assert scales == [150 / 72]


# --- cache ---


def test_cached_pages_reads_a_pdf_once(pdf: Callable[..., Path], tools: FakeTools) -> None:
    tools.set_docling(TEXT)
    path = pdf(TEXT)
    copy = path.with_name("copy.pdf")
    copy.write_bytes(path.read_bytes())
    cache = path.parent / "pages"
    first = pages.cached_pages(path, cache)
    assert first == [Page(number=1, text=TEXT, tool="docling", large_image=False)]
    assert pages.cached_pages(path, cache) == first
    assert pages.cached_pages(copy, cache) == first
    assert len(tools.calls) == 1
    assert len(list(cache.iterdir())) == 1  # and no temporary file


def test_cached_pages_still_reads_files_without_the_crossed_out_mark(
    pdf: Callable[..., Path], tools: FakeTools
) -> None:
    path = pdf(TEXT)
    cache = path.parent / "pages"
    pages.cached_pages(path, cache)
    (saved,) = cache.iterdir()
    old = json.loads(saved.read_text())
    del old[0]["crossed_out"]
    saved.write_text(json.dumps(old))
    assert pages.cached_pages(path, cache)[0].crossed_out is False


def test_cached_pages_saves_nothing_when_reading_fails(tmp_path: Path) -> None:
    broken = tmp_path / "broken.pdf"
    broken.write_bytes(b"%PDF broken")
    with pytest.raises(pypdfium2.PdfiumError):
        pages.cached_pages(broken, tmp_path / "pages")
    assert not list(tmp_path.glob("pages/*"))
