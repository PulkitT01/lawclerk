"""Download the BK6 rulings of the Bundesnetzagentur with the Hochfrequenz scraper.

The scraper loses files whose link ends in .html although it opens a PDF. This module gets
those too, and keeps a download only if it is complete (ADR 0004).

Run from the repository root: ``uv run python -m lawclerk.ingest.rulings``
"""

import asyncio
import logging
import shutil
import time
from collections.abc import Sequence
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from typing import Final
from urllib.parse import urljoin, urlsplit

import httpx
from bnetza_bk6_scraper import BnetzaBk6Scraper
from bnetza_bk6_scraper.discovery import ABGESCHLOSSENE_URL, LAUFENDE_URL
from bnetza_bk6_scraper.models import Document, Proceeding
from bnetza_bk6_scraper.parse import aktenzeichen_from_url, filename_from_url, parse_index_page

logger = logging.getLogger(__name__)

OUTPUT_DIR: Final = Path("data/raw/bk6")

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


def add_file(folder: Path, case: Proceeding, response: httpx.Response, title: str) -> None:
    """Save a recovered file in the case folder and add it to the case's documents."""
    url = str(response.url)
    name = PurePosixPath(filename_from_url(url))
    path = case_dir(folder, case) / name
    number = 2
    while path.exists():
        path = path.with_name(f"{name.stem}_{number}{name.suffix}")
        number += 1
    path.write_bytes(response.content)
    case.documents.append(
        Document(
            title=title or path.name,
            doc_type=name.stem.removeprefix(f"{case.aktenzeichen}_"),
            source_url=url,
            filename=path.name,
        )
    )


def recover(client: httpx.Client, folder: Path, case: Proceeding) -> list[str]:
    """Download the files of case that the scraper lost. Return what could not be downloaded.

    A lost file is either a page of the case that is really a file, or a link on a page that
    ends in .html but opens a file.
    """
    problems: list[str] = []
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


def main() -> None:
    """Download all BK6 rulings to OUTPUT_DIR."""
    logging.getLogger("httpx").setLevel(logging.WARNING)  # else one line per request
    with httpx.Client(timeout=60.0, follow_redirects=True) as client:
        ingest(client, OUTPUT_DIR)


if __name__ == "__main__":
    main()
