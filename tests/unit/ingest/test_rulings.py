from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from bnetza_bk6_scraper.discovery import ABGESCHLOSSENE_URL, LAUFENDE_URL
from bnetza_bk6_scraper.models import Document, Proceeding, ProceedingPage

from lawclerk.ingest import rulings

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
