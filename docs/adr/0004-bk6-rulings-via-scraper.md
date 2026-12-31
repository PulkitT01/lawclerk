# 0004: BK6 rulings fetched with the Hochfrequenz scraper

Status: accepted (30-12-2026), after the first real run passed.

## Context
- I need the BK6 rulings as raw files. My first attempt (PR 17, closed) mirrored the whole site and was too much code.
- `bnetza_bk6_scraper` (MIT) already downloads every case on the two BK6 case lists, with a `metadata.json` per case.
- Trial runs: 2024 gave 11 cases and 46 files, 2019 gave 37 cases and 45 files, both with "0 failures".
- It still lost rulings. Some links end in `.html` but open a PDF:
  - on a case page, it ignores the link (BK6-24-187);
  - on a case list, it saves the PDF as a broken web page (BK6-19-601).

## Decision
- `uv run lawclerk ingest rulings` runs the scraper's `mirror()` for all years. One more line in `INGESTERS`, one new module `ingest/rulings.py`.
- New dependency `bnetza_bk6_scraper==0.1.2`. It brings `aiohttp<3.14`, `beautifulsoup4`, `lxml` and `typer`.
- Then my own step recovers the lost files. For every page in `metadata.json`:
  - request it again with httpx;
  - if a file comes back, save it and remove the broken web page;
  - if a page comes back, download its `.html` links that have the site's `Publication` class.
- Recovered files go in the case folder and into `documents` in `metadata.json`, with their source URL. A name that is already taken is never overwritten.
- Added on 31-12-2026: files of a case that overwrote each other are downloaded again, each under its own name.
  - It happens when two links have the same file name, or names that only differ in upper and lower case, which macOS treats as the same.
  - The first keeps its name, the next gets `_2`. The names are the same on macOS and Linux.
- Output is `data/raw/bk6/`. The November download in `data/raw/rulings/` stays as it is.
- Each run downloads into a fresh folder and replaces the old one only if it is complete:
  - every case on the lists is there;
  - every document in `metadata.json` exists and is a real file, not the firewall's error page.
- An incomplete run names what is missing, keeps the old folder and exits with an error.

## Alternatives
- The scraper as it is: no code of mine, but rulings go missing without an error.
- Its crawl mode (`mirror_seeds`): about 2,600 files, mostly technical formats and notices, and no title, status or date per case.
- Search the saved web pages for lost links instead of requesting the pages again: fewer requests, but pages of the same phase overwrite each other on disk.
- Keep an incomplete run and only warn: simpler, but a missing ruling is easy to overlook.

## Consequences
- First real run: 351 cases, 822 files, 671 MB, about 4 minutes.
- 25 of those files were lost by the scraper: 4 rulings, 9 other case documents and 12 consultation comments.
- About 420 extra small requests per run.
- 3 files are listed twice in `metadata.json`, because their page links them twice. Later steps must not count them twice.
- Some cases have no file. Their page is the only text, so the saved web pages matter too.
- No history: a file the site changes or removes is gone after the next complete run.
- One file that keeps failing blocks every update until I look at it.
- The scraper identifies itself as Chrome, because the firewall rejects some clients.
- Known gaps, compared with the November download:
  - topic pages and pages deeper inside a case;
  - 81 comments on one page of BK6-24-210-1, whose links have no `Publication` class;
  - 6 PDFs linked straight from the case lists;
  - 8 consultation comments with the same name as another file in their case.
- Later: filter out rulings that concern a single company. The case lists have a column for who a case concerns, which the scraper doesn't save.

## Checks
- Unit tests on a fake site, no network: both kinds of lost file, a taken name, a missing case, an incomplete run.
- The real run recovered both BK6-19-601 rulings, the 3 files of BK6-19-016 and the BK6-24-187 ruling.
