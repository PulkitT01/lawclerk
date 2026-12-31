"""Download the BK6 rulings of the Bundesnetzagentur and split their PDFs into page chunks.

The Hochfrequenz scraper loses files whose link ends in .html although it opens a PDF. This
module gets those too, and keeps a download only if it is complete (ADR 0004). Then every PDF
page becomes one chunk (ADR 0005, see pages.py).

Run from the repository root: ``uv run python -m lawclerk.ingest.rulings``
"""

import asyncio
import importlib.util
import logging
import shutil
import time
from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import date
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from typing import Final, Literal
from urllib.parse import urljoin, urlsplit

import httpx
from bnetza_bk6_scraper import BnetzaBk6Scraper
from bnetza_bk6_scraper.discovery import ABGESCHLOSSENE_URL, LAUFENDE_URL
from bnetza_bk6_scraper.models import Document, Proceeding
from bnetza_bk6_scraper.parse import aktenzeichen_from_url, filename_from_url, parse_index_page
from pydantic import BaseModel

from lawclerk.ingest import pages, statutes

logger = logging.getLogger(__name__)

OUTPUT_DIR: Final = Path("data/raw/bk6")
PROCESSED_DIR: Final = Path("data/processed/bk6")

# Links on the site start here, not at the page they are on (its <base href="/">)
SITE: Final = "https://www.bundesnetzagentur.de/"

# The firewall sends this with status 200 instead of the page
FIREWALL_TEXT: Final = b"The requested URL was rejected"

TRIES: Final = 3


def get(client: httpx.Client, url: str) -> httpx.Response:
    """Request url, trying again after network errors, 429, 5xx and the firewall page."""
    for attempt in range(1, TRIES + 1):
        try:
            response = client.get(url)
            if response.status_code != 429 and response.status_code < 500:
                response.raise_for_status()
                if FIREWALL_TEXT not in response.content:
                    return response
                raise httpx.TransportError("rejected by the firewall")
            raise httpx.TransportError(f"status {response.status_code}")
        except httpx.TransportError:
            if attempt == TRIES:
                raise
            time.sleep(2**attempt)
    raise AssertionError("unreachable")


class FileLinkParser(HTMLParser):
    """Collects the links that the site marks as files but that end in .html."""

    def __init__(self) -> None:
        super().__init__()
        self.links: list[tuple[str, str]] = []  # (absolute URL, link text)
        self._in_link = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "a":
            return
        values = dict(attrs)
        href = values.get("href") or ""
        self._in_link = "Publication" in (values.get("class") or "").split() and urlsplit(
            href
        ).path.endswith(".html")
        if self._in_link:
            self.links.append((urljoin(SITE, href), ""))

    def handle_endtag(self, tag: str) -> None:
        if tag == "a":
            self._in_link = False

    def handle_data(self, data: str) -> None:
        if self._in_link:
            url, text = self.links[-1]
            self.links[-1] = (url, text + data)


def file_links(html: str) -> list[tuple[str, str]]:
    """Return (absolute URL, link text) of every file link in html that ends in .html."""
    parser = FileLinkParser()
    parser.feed(html)
    return [(url, " ".join(text.split())) for url, text in parser.links]


def is_file(data: bytes) -> bool:
    """Return whether data is a document, not a web page or nothing at all."""
    return data.lstrip()[:1] not in (b"", b"<")


def case_dir(folder: Path, case: Proceeding) -> Path:
    """Return the folder the scraper stores case in."""
    return folder / str(case.year) / case.aktenzeichen


def free_path(folder: Path, filename: str) -> Path:
    """Return the path for a new file in folder, numbered if the name is taken.

    Upper and lower case count as the same name, as on macOS, so every system gets the same names.
    """
    taken = {path.name.lower() for path in folder.iterdir()}
    name = PurePosixPath(filename)
    path = folder / name
    number = 2
    while path.name.lower() in taken:
        path = folder / f"{name.stem}_{number}{name.suffix}"
        number += 1
    return path


def add_file(folder: Path, case: Proceeding, response: httpx.Response, title: str) -> None:
    """Save a recovered file in the case folder and add it to the case's documents."""
    url = str(response.url)
    name = PurePosixPath(filename_from_url(url))
    path = free_path(case_dir(folder, case), name.name)
    path.write_bytes(response.content)
    case.documents.append(
        Document(
            title=title or path.name,
            doc_type=name.stem.removeprefix(f"{case.aktenzeichen}_"),
            source_url=url,
            filename=path.name,
        )
    )


def separate(client: httpx.Client, folder: Path, case: Proceeding) -> list[str]:
    """Download the files of case again that overwrote each other. Return what failed.

    The scraper doesn't notice when two files of a case have the same name, or names that only
    differ in upper and lower case, which macOS treats as the same.
    """
    names: defaultdict[str, dict[str, list[Document]]] = defaultdict(dict)
    for document in case.documents:
        versions = names[document.filename.lower()]
        versions.setdefault(urlsplit(document.source_url).path, []).append(document)

    problems: list[str] = []
    for versions in names.values():
        if len(versions) == 1:  # one file, even if the case lists it twice
            continue
        for documents in versions.values():
            (case_dir(folder, case) / documents[0].filename).unlink(missing_ok=True)
        for documents in versions.values():
            url = documents[0].source_url
            try:
                content = get(client, url).content
            except httpx.HTTPError as error:
                problems.append(f"{case.aktenzeichen}: {url}: {error}")
                continue
            if not is_file(content):
                problems.append(f"{case.aktenzeichen}: {url}: a web page, not a file")
                continue
            path = free_path(case_dir(folder, case), documents[0].filename)
            path.write_bytes(content)
            for document in documents:
                document.filename = path.name
    return problems


def recover(client: httpx.Client, folder: Path, case: Proceeding) -> list[str]:
    """Download the files of case that the scraper lost. Return what could not be downloaded.

    A lost file is either a page of the case that is really a file, or a link on a page that
    ends in .html but opens a file. Files that overwrote each other are lost too.
    """
    problems = separate(client, folder, case)
    seen: set[str] = set()  # the same link can be on several pages, with another query

    def fetch(url: str) -> httpx.Response | None:
        path = urlsplit(url).path
        if path in seen:
            return None
        seen.add(path)
        try:
            return get(client, url)
        except httpx.HTTPError as error:
            problems.append(f"{case.aktenzeichen}: {url}: {error}")
            return None

    for page in case.pages:
        response = fetch(page.source_url)
        if response is None:
            continue
        if is_file(response.content):
            add_file(folder, case, response, title="")
            # The scraper saved this file as a web page, which destroyed it
            broken = case_dir(folder, case) / f"{case.aktenzeichen}_{page.phase}.html"
            if broken.exists() and b"%PDF" in broken.read_bytes()[:200]:
                broken.unlink()
            continue
        for url, title in file_links(response.text):
            file = fetch(url)
            if file is None:
                continue
            if is_file(file.content):
                add_file(folder, case, file, title)
            else:
                problems.append(f"{case.aktenzeichen}: {url}: a web page, not a file")

    metadata = case_dir(folder, case) / "metadata.json"
    metadata.write_text(case.model_dump_json(indent=2), encoding="utf-8")
    return problems


def listed_cases(client: httpx.Client) -> set[str]:
    """Return the Aktenzeichen (case number) of every case on the two BK6 case lists."""
    cases: set[str] = set()
    for list_url in (LAUFENDE_URL, ABGESCHLOSSENE_URL):
        found: set[str] = set()
        for url in parse_index_page(get(client, list_url).text, base_url=list_url):
            try:
                found.add(aktenzeichen_from_url(url))
            except ValueError:
                logger.warning("No case number in %s", url)
        if not found:
            raise ValueError(f"No cases found on {list_url}")
        cases |= found
    return cases


def missing(folder: Path, cases: Sequence[Proceeding], listed: set[str]) -> list[str]:
    """Return the listed cases and the documents of cases that are not in folder."""
    downloaded = {case.aktenzeichen for case in cases}
    problems = [f"{number}: case not downloaded" for number in sorted(listed - downloaded)]
    for case in cases:
        for document in case.documents:
            path = case_dir(folder, case) / document.filename
            if not path.is_file() or not is_file(path.read_bytes()):
                problems.append(f"{case.aktenzeichen}: {document.filename}")
    return problems


def scrape(folder: Path) -> list[Proceeding]:
    """Download every case on the BK6 case lists into folder with the Hochfrequenz scraper."""
    return asyncio.run(BnetzaBk6Scraper().mirror(folder))


def ingest(client: httpx.Client, output_dir: Path) -> None:
    """Download all cases and replace output_dir with them if nothing is missing."""
    listed = listed_cases(client)
    new = output_dir.with_name(f"{output_dir.name}.new")
    if new.exists():
        shutil.rmtree(new)
    new.mkdir(parents=True)

    cases = scrape(new)
    scraped = sum(len(case.documents) for case in cases)
    print(f"BK6: {len(cases)} cases, {scraped} files from the scraper", flush=True)
    problems = [problem for case in cases for problem in recover(client, new, case)]
    total = sum(len(case.documents) for case in cases)
    print(f"BK6: {total - scraped} lost files recovered")

    problems += missing(new, cases, listed)
    if problems:
        for problem in problems:
            logger.error("Missing: %s", problem)
        logger.error("Incomplete, so %s stays as it was. The new files are in %s", output_dir, new)
        raise SystemExit(1)

    old = output_dir.with_name(f"{output_dir.name}.old")
    if output_dir.exists():
        if old.exists():
            shutil.rmtree(old)
        output_dir.rename(old)
    new.rename(output_dir)
    if old.exists():
        shutil.rmtree(old)
    print(f"BK6: wrote {total} files of {len(cases)} cases to {output_dir}")


class RulingChunk(BaseModel):
    """The text of one PDF page, with everything needed to cite it."""

    id: str  # <case>/<file name>#p<page>
    case: str  # Aktenzeichen (case number)
    title: str
    stand: date | None  # when the case was last updated
    status: str | None
    document: str  # title of the document
    doc_type: str
    filename: str
    page: int
    text: str
    source_url: str
    tool: Literal["docling", "mineru"]  # which tool read the page
    large_image: bool  # words inside the image may be missing
    crossed_out: bool  # the page had crossed-out text, which is left out: check the PDF


def pdf_documents(case: Proceeding) -> list[Document]:
    """Return the PDFs of case, each file once even if the case lists it twice."""
    documents: dict[str, Document] = {}
    for document in case.documents:
        if document.filename.lower().endswith(".pdf"):
            documents.setdefault(document.filename, document)
    return list(documents.values())


def case_chunks(folder: Path, case: Proceeding, cache_dir: Path) -> list[RulingChunk]:
    """Return one chunk for every page with text in the PDFs of case."""
    return [
        RulingChunk(
            id=f"{case.aktenzeichen}/{document.filename}#p{page.number}",
            case=case.aktenzeichen,
            title=case.title,
            stand=case.stand,
            status=case.status,
            document=document.title,
            doc_type=document.doc_type,
            filename=document.filename,
            page=page.number,
            text=page.text,
            source_url=document.source_url,
            tool=page.tool,
            large_image=page.large_image,
            crossed_out=page.crossed_out,
        )
        for document in pdf_documents(case)
        for page in pages.cached_pages(case_dir(folder, case) / document.filename, cache_dir)
        if page.text
    ]


def process(raw_dir: Path, processed_dir: Path) -> None:
    """Write the chunks of every case in raw_dir to processed_dir, one file per case.

    A case with a PDF that can't be read keeps its old file.
    """
    cache_dir = processed_dir / "pages"
    problems: list[str] = []
    outputs: set[Path] = set()
    tools: Counter[str] = Counter()
    empty = written = 0
    for metadata in sorted(raw_dir.glob("*/*/metadata.json")):
        case = Proceeding.model_validate_json(metadata.read_bytes())
        output = processed_dir / str(case.year) / f"{case.aktenzeichen}.jsonl"
        outputs.add(output)
        complete = True
        for document in pdf_documents(case):
            try:
                read = pages.cached_pages(metadata.with_name(document.filename), cache_dir)
            except Exception as error:  # the tools raise many kinds; one PDF must not stop the rest
                logger.warning("Can't read %s", document.filename, exc_info=True)
                problems.append(f"{case.aktenzeichen}: {document.filename}: {error}")
                complete = False
                continue
            tools.update(page.tool for page in read)
            # An empty MinerU page is a scan with something on it that MinerU couldn't read
            no_text = [
                f"{page.number} (mineru)" if page.tool == "mineru" else str(page.number)
                for page in read
                if not page.text
            ]
            if no_text:
                name = f"{case.aktenzeichen}: {document.filename}"
                logger.info("%s: no text on pages %s", name, ", ".join(no_text))
                empty += len(no_text)
        if complete:
            statutes.write_jsonl(case_chunks(raw_dir, case, cache_dir), output)
            written += 1

    for old in set(processed_dir.glob("*/*.jsonl")) - outputs:
        old.unlink()
    print(
        f"BK6: {tools.total()} pages ({tools['docling']} docling, {tools['mineru']} mineru), "
        f"{empty} empty, {written} cases written to {processed_dir}"
    )
    if problems:
        for problem in problems:
            logger.error("Not read: %s", problem)
        raise SystemExit(1)


def require_pdf_tools() -> None:
    """Stop if Docling or MinerU isn't installed."""
    if not all(importlib.util.find_spec(name) for name in ("docling", "mineru")):
        raise SystemExit("Reading the rulings needs Docling and MinerU: run `uv sync --extra pdf`")


def main() -> None:
    """Download all BK6 rulings to OUTPUT_DIR and write their page chunks to PROCESSED_DIR."""
    require_pdf_tools()  # before the download, which takes minutes
    logging.getLogger("httpx").setLevel(logging.WARNING)  # else one line per request
    with httpx.Client(timeout=60.0, follow_redirects=True) as client:
        ingest(client, OUTPUT_DIR)
    process(OUTPUT_DIR, PROCESSED_DIR)


if __name__ == "__main__":
    main()
