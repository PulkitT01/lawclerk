import json
from collections.abc import Callable
from datetime import date
from pathlib import Path

import httpx
import pytest
from bnetza_bk6_scraper.discovery import ABGESCHLOSSENE_URL, LAUFENDE_URL
from bnetza_bk6_scraper.models import Document, Proceeding, ProceedingPage

from lawclerk.ingest import pages, rulings
from lawclerk.ingest.pages import Page

CASES = "/DE/Beschlusskammern/1_GZ/BK6-GZ"
PAGE = f"{CASES}/2024/BK6-24-187/BK6-24-187_beschluss.html"
HIDDEN = f"{CASES}/2024/BK6-24-187/BK6-24-187_beschluss_v_29.10.24"
FIREWALL = "<html>The requested URL was rejected. Please consult with your administrator.</html>"

# What the fake site answers per path: a page (str), a file (bytes), a redirect or an error
type Site = dict[str, str | bytes | httpx.Response]


def redirect(path: str) -> httpx.Response:
    return httpx.Response(301, headers={"Location": f"{path}?__blob=publicationFile&v=2"})


def client_for(site: Site, requests: list[str] | None = None) -> httpx.Client:
    """A client whose requests are answered from site; other paths are a 404."""

    def answer(request: httpx.Request) -> httpx.Response:
        if requests is not None:
            requests.append(request.url.path)
        content = site.get(request.url.path)
        if content is None:
            return httpx.Response(404)
        if isinstance(content, httpx.Response):
            return httpx.Response(content.status_code, headers=content.headers)
        if isinstance(content, str):
            return httpx.Response(200, html=content)
        return httpx.Response(200, content=content, headers={"Content-Type": "application/pdf"})

    return httpx.Client(transport=httpx.MockTransport(answer), follow_redirects=True)


def link(path: str, text: str = "Beschluss", css: str = "RichTextIntLink Publication FTpdf") -> str:
    # The site's links have no leading slash: its <base href="/"> makes them start at the root
    return f'<a class="{css}" href="{path.lstrip("/")}?nn=1"><span>{text}</span></a>'


def make_case(folder: Path, *pages: str, documents: tuple[str, ...] = ()) -> Proceeding:
    """A case as the scraper returns and stores it, with one saved web page per phase."""
    case = Proceeding(
        aktenzeichen="BK6-24-187",
        year=2024,
        title="BK6-24-187",
        pages=[
            ProceedingPage(phase="beschluss", source_url=f"https://www.bundesnetzagentur.de{page}")
            for page in pages
        ],
        documents=[
            Document(title=name, doc_type="x", source_url=f"https://x/{name}", filename=name)
            for name in documents
        ],
    )
    case_dir = folder / "2024" / "BK6-24-187"
    case_dir.mkdir(parents=True)
    (case_dir / "BK6-24-187_beschluss.html").write_text("<main>a page</main>")
    for name in documents:
        (case_dir / name).write_bytes(b"%PDF scraped")
    (case_dir / "metadata.json").write_text(case.model_dump_json())
    return case


def stored(folder: Path) -> Proceeding:
    path = folder / "2024" / "BK6-24-187" / "metadata.json"
    return Proceeding.model_validate_json(path.read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("time.sleep", lambda seconds: None)


# --- get ---


@pytest.mark.parametrize("first", [httpx.Response(503), httpx.Response(200, html=FIREWALL)])
def test_get_tries_again_after_a_temporary_error(first: httpx.Response) -> None:
    answers = iter([first, httpx.Response(200, html="ok")])
    client = httpx.Client(transport=httpx.MockTransport(lambda request: next(answers)))
    assert rulings.get(client, "https://x/").text == "ok"


def test_get_gives_up_when_the_firewall_keeps_rejecting() -> None:
    requests: list[str] = []
    with pytest.raises(httpx.HTTPError, match="firewall"):
        rulings.get(client_for({"/p": FIREWALL}, requests), "https://x/p")
    assert len(requests) == 3


def test_get_does_not_repeat_a_404() -> None:
    requests: list[str] = []
    with pytest.raises(httpx.HTTPStatusError):
        rulings.get(client_for({}, requests), "https://x/p")
    assert len(requests) == 1


# --- file_links ---


def test_file_links_finds_only_html_links_the_site_marks_as_files() -> None:
    html = (
        link(f"{HIDDEN}.html", "Beschluss vom 29.10.2024")
        + link(PAGE, "a page", css="RichTextIntLink")
        + link(f"{CASES}/anlage.pdf", "the scraper gets this one")
        + "<a>no href</a>"
    )
    assert rulings.file_links(html) == [
        (f"https://www.bundesnetzagentur.de{HIDDEN}.html?nn=1", "Beschluss vom 29.10.2024")
    ]


# --- recover ---


def test_recover_saves_a_file_hidden_behind_an_html_link(tmp_path: Path) -> None:
    case = make_case(tmp_path, PAGE, documents=("anlage.pdf",))
    site: Site = {
        PAGE: link(f"{HIDDEN}.html", "Beschluss vom 29.10.2024"),
        f"{HIDDEN}.html": redirect(f"{HIDDEN}.pdf"),
        f"{HIDDEN}.pdf": b"%PDF ruling",
    }
    assert rulings.recover(client_for(site), tmp_path, case) == []
    name = "BK6-24-187_beschluss_v_29.10.24.pdf"
    assert (tmp_path / "2024" / "BK6-24-187" / name).read_bytes() == b"%PDF ruling"
    scraped, recovered = stored(tmp_path).documents
    assert scraped.filename == "anlage.pdf"
    assert recovered == Document(
        title="Beschluss vom 29.10.2024",
        doc_type="beschluss_v_29.10.24",
        source_url=f"https://www.bundesnetzagentur.de{HIDDEN}.pdf?__blob=publicationFile&v=2",
        filename=name,
    )
    assert (tmp_path / "2024" / "BK6-24-187" / "BK6-24-187_beschluss.html").exists()


def test_recover_saves_every_page_that_is_a_file_and_drops_the_broken_page(tmp_path: Path) -> None:
    first, second = f"{CASES}/BK6-15-045_Ae_Beschluss", f"{CASES}/BK6-12-277_Ae_Beschluss"
    case = make_case(tmp_path, f"{first}.html", f"{second}.html")
    case_dir = tmp_path / "2024" / "BK6-24-187"
    (case_dir / "BK6-24-187_beschluss.html").write_text("<body>\n <p>\n  %PDF-1.7 %\x00")
    site: Site = {
        f"{first}.html": redirect(f"{first}.pdf"),
        f"{first}.pdf": b"%PDF 1",
        f"{second}.html": redirect(f"{second}.pdf"),
        f"{second}.pdf": b"%PDF 2",
    }
    assert rulings.recover(client_for(site), tmp_path, case) == []
    assert (case_dir / "BK6-15-045_Ae_Beschluss.pdf").read_bytes() == b"%PDF 1"
    assert (case_dir / "BK6-12-277_Ae_Beschluss.pdf").read_bytes() == b"%PDF 2"
    assert not (case_dir / "BK6-24-187_beschluss.html").exists()
    assert len(stored(tmp_path).documents) == 2


def test_recover_never_overwrites_a_name_that_is_taken(tmp_path: Path) -> None:
    case = make_case(tmp_path, PAGE, documents=("leitlinien.pdf",))
    site: Site = {
        PAGE: link("/a/leitlinien.html"),
        "/a/leitlinien.html": redirect("/a/leitlinien.pdf"),
        "/a/leitlinien.pdf": b"%PDF other",
    }
    assert rulings.recover(client_for(site), tmp_path, case) == []
    case_dir = tmp_path / "2024" / "BK6-24-187"
    assert (case_dir / "leitlinien.pdf").read_bytes() == b"%PDF scraped"
    assert (case_dir / "leitlinien_2.pdf").read_bytes() == b"%PDF other"
    assert [d.filename for d in stored(tmp_path).documents] == [
        "leitlinien.pdf",
        "leitlinien_2.pdf",
    ]


def test_recover_saves_files_whose_names_differ_only_in_case_separately(tmp_path: Path) -> None:
    # On macOS the scraper saves the second one over the first
    case = make_case(tmp_path, documents=("Dok.pdf", "anlage.pdf", "dok.pdf"))
    site: Site = {"/Dok.pdf": b"%PDF accessible", "/dok.pdf": b"%PDF normal"}
    assert rulings.recover(client_for(site), tmp_path, case) == []
    case_dir = tmp_path / "2024" / "BK6-24-187"
    assert {path.name: path.read_bytes() for path in case_dir.glob("*.pdf")} == {
        "Dok.pdf": b"%PDF accessible",
        "anlage.pdf": b"%PDF scraped",
        "dok_2.pdf": b"%PDF normal",
    }
    assert [(d.source_url, d.filename) for d in stored(tmp_path).documents] == [
        ("https://x/Dok.pdf", "Dok.pdf"),
        ("https://x/anlage.pdf", "anlage.pdf"),
        ("https://x/dok.pdf", "dok_2.pdf"),
    ]


def test_recover_leaves_a_file_listed_twice_alone(tmp_path: Path) -> None:
    case = make_case(tmp_path, documents=("a.pdf", "a.pdf"))
    requests: list[str] = []
    assert rulings.recover(client_for({}, requests), tmp_path, case) == []
    assert requests == []
    assert [d.filename for d in stored(tmp_path).documents] == ["a.pdf", "a.pdf"]


@pytest.mark.parametrize("answer", [None, "<html>a page, not a file</html>"])
def test_recover_reports_an_overwritten_file_it_cannot_get(
    tmp_path: Path, answer: str | None
) -> None:
    case = make_case(tmp_path, documents=("Dok.pdf", "dok.pdf"))
    site: Site = {"/dok.pdf": b"%PDF normal"}
    if answer is not None:
        site["/Dok.pdf"] = answer
    (problem,) = rulings.recover(client_for(site), tmp_path, case)
    assert "BK6-24-187" in problem and "https://x/Dok.pdf" in problem


def test_recover_saves_a_file_linked_from_two_pages_once(tmp_path: Path) -> None:
    other = f"{CASES}/2024/BK6-24-187/BK6-24-187_verfahren.html"
    case = make_case(tmp_path, PAGE, other)
    site: Site = {
        PAGE: link(f"{HIDDEN}.html"),
        other: link(f"{HIDDEN}.html"),
        f"{HIDDEN}.html": redirect(f"{HIDDEN}.pdf"),
        f"{HIDDEN}.pdf": b"%PDF ruling",
    }
    assert rulings.recover(client_for(site), tmp_path, case) == []
    assert len(stored(tmp_path).documents) == 1


@pytest.mark.parametrize("answer", [None, "<html>a page, not a file</html>", FIREWALL])
def test_recover_reports_a_link_that_gives_no_file(tmp_path: Path, answer: str | None) -> None:
    case = make_case(tmp_path, PAGE)
    site: Site = {PAGE: link(f"{HIDDEN}.html")}
    if answer is not None:
        site[f"{HIDDEN}.html"] = answer
    (problem,) = rulings.recover(client_for(site), tmp_path, case)
    assert "BK6-24-187" in problem and f"{HIDDEN}.html" in problem
    assert stored(tmp_path).documents == []


def test_recover_reports_a_page_that_fails(tmp_path: Path) -> None:
    case = make_case(tmp_path, PAGE)
    (problem,) = rulings.recover(client_for({}), tmp_path, case)
    assert PAGE in problem


# --- missing ---


def test_missing_accepts_a_complete_download(tmp_path: Path) -> None:
    case = make_case(tmp_path, PAGE, documents=("anlage.pdf",))
    assert rulings.missing(tmp_path, [case], {"BK6-24-187"}) == []


def test_missing_names_cases_and_files_that_did_not_arrive(tmp_path: Path) -> None:
    case = make_case(tmp_path, PAGE, documents=("gone.pdf", "empty.pdf", "firewall.pdf"))
    case_dir = tmp_path / "2024" / "BK6-24-187"
    (case_dir / "gone.pdf").unlink()
    (case_dir / "empty.pdf").write_bytes(b"")
    (case_dir / "firewall.pdf").write_text(FIREWALL)
    assert rulings.missing(tmp_path, [case], {"BK6-24-187", "BK6-24-999"}) == [
        "BK6-24-999: case not downloaded",
        "BK6-24-187: gone.pdf",
        "BK6-24-187: empty.pdf",
        "BK6-24-187: firewall.pdf",
    ]


# --- ingest ---

LISTS: Site = {
    httpx.URL(LAUFENDE_URL).path: link(PAGE, css="x") + link("/BK06/topic.html", css="x"),
    httpx.URL(ABGESCHLOSSENE_URL).path: link(PAGE, css="x"),
}


@pytest.fixture
def fake_scraper(monkeypatch: pytest.MonkeyPatch) -> Callable[[Path], list[Proceeding]]:
    def scrape(folder: Path) -> list[Proceeding]:
        return [make_case(folder, PAGE, documents=("anlage.pdf",))]

    monkeypatch.setattr(rulings, "scrape", scrape)
    return scrape


def test_listed_cases_reads_both_lists() -> None:
    assert rulings.listed_cases(client_for(LISTS)) == {"BK6-24-187"}


@pytest.mark.usefixtures("fake_scraper")
def test_ingest_replaces_the_old_folder_when_complete(tmp_path: Path) -> None:
    output = tmp_path / "raw" / "bk6"
    output.mkdir(parents=True)
    (output / "old.pdf").touch()
    # Leftovers of runs that were killed
    for leftover in ("bk6.new", "bk6.old"):
        (tmp_path / "raw" / leftover / "2024" / "BK6-24-187").mkdir(parents=True)
    rulings.ingest(client_for(LISTS | {PAGE: "<main>no links</main>"}), output)
    assert (output / "2024" / "BK6-24-187" / "anlage.pdf").exists()
    assert not (output / "old.pdf").exists()
    assert [path.name for path in output.parent.iterdir()] == ["bk6"]


@pytest.mark.usefixtures("fake_scraper")
def test_ingest_works_on_the_first_run(tmp_path: Path) -> None:
    output = tmp_path / "raw" / "bk6"
    rulings.ingest(client_for(LISTS | {PAGE: "<main>no links</main>"}), output)
    assert (output / "2024" / "BK6-24-187" / "anlage.pdf").exists()


@pytest.mark.usefixtures("fake_scraper")
def test_ingest_keeps_the_old_folder_when_incomplete(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    output = tmp_path / "raw" / "bk6"
    output.mkdir(parents=True)
    (output / "old.pdf").touch()
    with pytest.raises(SystemExit) as exit_info:
        rulings.ingest(client_for(LISTS | {PAGE: link(f"{HIDDEN}.html")}), output)
    assert exit_info.value.code == 1
    assert [path.name for path in output.iterdir()] == ["old.pdf"]
    assert f"{HIDDEN}.html" in caplog.text


def test_ingest_never_accepts_an_empty_case_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rulings, "scrape", lambda folder: [])
    empty: Site = dict.fromkeys(LISTS, "<main>redesigned</main>")
    with pytest.raises(ValueError, match="No cases found"):
        rulings.ingest(client_for(empty), tmp_path / "raw" / "bk6")
    assert not (tmp_path / "raw" / "bk6").exists()


# --- chunks ---


@pytest.fixture
def pdf_pages(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Page]]:
    """What the fake PDF reader returns per file name; other files can't be read."""
    known: dict[str, list[Page]] = {}

    def cached_pages(path: Path, cache_dir: Path) -> list[Page]:
        if path.name not in known:
            raise ValueError("damaged")
        return known[path.name]

    monkeypatch.setattr(pages, "cached_pages", cached_pages)
    return known


def page(number: int, text: str = "Der Antrag wird abgelehnt.") -> Page:
    return Page(number=number, text=text, tool="docling", large_image=False)


def test_case_chunks_has_one_chunk_per_page_with_its_source(
    tmp_path: Path, pdf_pages: dict[str, list[Page]]
) -> None:
    case = make_case(tmp_path, PAGE, documents=("beschluss.pdf",))
    case.title, case.stand, case.status = "Netzanschluss", date(2024, 10, 29), "abgeschlossen"
    pdf_pages["beschluss.pdf"] = [
        page(1),
        Page(number=2, text="Tenor", tool="mineru", large_image=False, crossed_out=True),
    ]
    first, second = rulings.case_chunks(tmp_path, case, tmp_path / "pages")
    assert first.text == "Der Antrag wird abgelehnt."
    assert second == rulings.RulingChunk(
        id="BK6-24-187/beschluss.pdf#p2",
        case="BK6-24-187",
        title="Netzanschluss",
        stand=date(2024, 10, 29),
        status="abgeschlossen",
        document="beschluss.pdf",
        doc_type="x",
        filename="beschluss.pdf",
        page=2,
        text="Tenor",
        source_url="https://x/beschluss.pdf",
        tool="mineru",
        large_image=False,
        crossed_out=True,
    )


def test_case_chunks_uses_a_file_listed_twice_once(
    tmp_path: Path, pdf_pages: dict[str, list[Page]]
) -> None:
    case = make_case(tmp_path, PAGE, documents=("a.pdf", "a.pdf"))
    pdf_pages["a.pdf"] = [page(1)]
    assert len(rulings.case_chunks(tmp_path, case, tmp_path / "pages")) == 1


def test_case_chunks_skips_empty_pages_and_excel_files(
    tmp_path: Path, pdf_pages: dict[str, list[Page]]
) -> None:
    case = make_case(tmp_path, PAGE, documents=("a.PDF", "table.xlsx"))
    pdf_pages["a.PDF"] = [page(1, text=""), page(2)]
    (chunk,) = rulings.case_chunks(tmp_path, case, tmp_path / "pages")
    assert chunk.page == 2


def add_case(folder: Path, number: str, document: str) -> None:
    """Store another case, with one document."""
    case = Proceeding(
        aktenzeichen=number,
        year=2023,
        title=number,
        documents=[Document(title="x", doc_type="x", source_url="https://x/", filename=document)],
    )
    case_dir = folder / "2023" / number
    case_dir.mkdir(parents=True)
    (case_dir / document).write_bytes(b"%PDF")
    (case_dir / "metadata.json").write_text(case.model_dump_json())


def test_process_writes_one_file_per_case_and_removes_old_ones(
    tmp_path: Path,
    pdf_pages: dict[str, list[Page]],
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    raw, processed = tmp_path / "raw", tmp_path / "processed"
    make_case(raw, PAGE, documents=("a.pdf",))
    add_case(raw, "BK6-23-001", "b.pdf")
    pdf_pages["a.pdf"] = [page(1), page(2)]
    unread = Page(number=2, text="", tool="mineru", large_image=False)
    pdf_pages["b.pdf"] = [page(1, text=""), unread]
    for old in ("2019/BK6-19-001.jsonl", "pages/abc.json"):
        (processed / old).parent.mkdir(parents=True)
        (processed / old).touch()
    with caplog.at_level("INFO"):
        rulings.process(raw, processed)
    assert sorted(str(path.relative_to(processed)) for path in processed.rglob("*.json*")) == [
        "2023/BK6-23-001.jsonl",
        "2024/BK6-24-187.jsonl",
        "pages/abc.json",
    ]
    lines = (processed / "2024" / "BK6-24-187.jsonl").read_text().splitlines()
    assert [json.loads(line)["id"] for line in lines] == [
        "BK6-24-187/a.pdf#p1",
        "BK6-24-187/a.pdf#p2",
    ]
    assert "4 pages (3 docling, 1 mineru), 2 empty, 2 cases" in capsys.readouterr().out
    assert "BK6-23-001: b.pdf: no text on pages 1, 2 (mineru)" in caplog.text


def test_process_reports_a_broken_pdf_and_still_writes_the_other_cases(
    tmp_path: Path,
    pdf_pages: dict[str, list[Page]],
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    raw, processed = tmp_path / "raw", tmp_path / "processed"
    add_case(raw, "BK6-23-001", "broken.pdf")
    make_case(raw, PAGE, documents=("a.pdf",))
    pdf_pages["a.pdf"] = [page(1)]
    old = processed / "2023" / "BK6-23-001.jsonl"
    old.parent.mkdir(parents=True)
    old.write_text("old")
    with pytest.raises(SystemExit) as exit_info:
        rulings.process(raw, processed)
    assert exit_info.value.code == 1
    assert old.read_text() == "old"
    assert (processed / "2024" / "BK6-24-187.jsonl").exists()
    assert "broken.pdf: damaged" in caplog.text
    assert "1 cases" in capsys.readouterr().out


def test_main_stops_before_the_download_without_the_pdf_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("importlib.util.find_spec", lambda name: None)
    monkeypatch.setattr(rulings, "ingest", lambda client, output: pytest.fail("downloaded"))
    with pytest.raises(SystemExit, match="uv sync --extra pdf"):
        rulings.main()


def test_main_processes_what_it_downloaded(monkeypatch: pytest.MonkeyPatch) -> None:
    steps: list[Path] = []
    monkeypatch.setattr("importlib.util.find_spec", lambda name: name)
    monkeypatch.setattr(rulings, "ingest", lambda client, output: steps.append(output))
    monkeypatch.setattr(rulings, "process", lambda raw, processed: steps.extend([raw, processed]))
    rulings.main()
    assert steps == [rulings.OUTPUT_DIR, rulings.OUTPUT_DIR, rulings.PROCESSED_DIR]
