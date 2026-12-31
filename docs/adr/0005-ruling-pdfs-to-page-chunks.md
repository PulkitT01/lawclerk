# 0005: Ruling PDFs become one chunk per page

Status: accepted (30-12-2026), full run done (31-12-2026)

## Context
- `data/raw/bk6/` has 810 PDFs with 22,316 pages. Retrieval needs their text, and every claim must lead back to a page.
- Most pages contain their own digital text. About 590 are images with almost no text.
- About 650 more are scans with old OCR text hidden behind the image. That text has errors ("Amleldung" for "Anmeldung").
- Many pages have tables, and a few have formulas.

## Decision
- One chunk per page. The longest page has about 7,500 characters of its own, so nearly all fit the 8,000 limit from the statutes.
- Each page is sorted in this order:
  - over 90% of its text objects are invisible: MinerU;
  - under 50 characters, and an image over 5% of the page: MinerU;
  - everything else: Docling, with its own OCR off.
- Two checks after Docling:
  - Formula: if Docling labels any block `formula`, the page uses MinerU's text.
  - Lost text: if over 1% and more than 15 characters are missing, MinerU reads the page too. I keep the version that lost less.
- How lost text is counted:
  - compare what the tool read with the PDF's own text, letters and digits only, by how often each character occurs;
  - include list numbers, which Docling stores separately;
  - count each table cell once, because Docling's Markdown repeats merged cells, which hides lost text;
  - ignore line numbers in the margin and "Seite 10" (page 10) footers.
- Contents lists are removed, not whole pages, because some also hold legal text. I find them by Docling's `document_index` label or by lines with dot leaders.
- Words split at a line break are joined again.
- Each chunk stores: case number, case title, status, document title and type, file name, page number, text, source URL, and which tool read it.
- A chunk is marked if an image covers over 30% of a page Docling read, because words inside the image may be missing.
- Output is `data/processed/bk6/<year>/<case>.jsonl`. Page texts are cached by the PDF's content hash, so a PDF is only read once.
- A PDF that can't be read is named at the end, with an error exit. Its case keeps the old output, the other cases are written.
- It runs as part of `lawclerk ingest rulings`, after the download, like the statutes.
- `pypdfium2` becomes a normal dependency. It is small, sorts the pages, and lets CI test that part.
- New optional extra `pdf` with `docling` and `mineru[torch]`. Without it, the command stops before the download and says what to install.

## Alternatives
- One tool for everything: MinerU alone needs over two days for all pages, Docling alone relies on the bad hidden text.
- Docling's own formula reader: 24 to 76 seconds a page, and wrong on the hardest formula.
- Docling's other table settings: both lost more text than the default.
- Other OCR tools on the same 27 pages: PaddleOCR-VL and Unlimited OCR 2 misread more words, GLM-OCR made text up.
- Chunks by heading or paragraph: closer to the meaning, but harder to cite and to check.
- A separate `process` command: no new download needed, but different from the statutes.

## Consequences
- The first run took about 5 hours. It can be stopped and continued. Later runs only read new PDFs.
- Result of the first run (new numbers in the addition below): 21,993 chunks from 22,316 pages. 20,898 pages were read by Docling, 1,418 by MinerU.
- 323 pages have no text: contents lists, diagrams, blank pages and blacked-out pages.
- About 62% of ruling pages end mid-sentence, so a sentence can be split over two chunks.
- MinerU's text on scans can't be checked, because there is no correct text to compare with.
- MinerU can drop list numbers and get small parts of a formula wrong. The page link is how to check.
- Docling repeats merged table cells in the chunk text. 13 chunks are over 8,000 characters, most of them because of that. The longest has 12,116.
- Neither tool reads words inside diagrams well. In the trial, 20 of 114 pages of `Entscheidung_Anlage_dazu_BK6-06-009.pdf` lack 3 to 43% of their text, and nothing marks them. I accept that: in the full run it is 64 of about 20,500 different Docling pages.
- `bk622128_anlage2.pdf` page 34 is a scanned diagram. MinerU returns it as a picture without text, so it has no chunk.
- The lost-text check doesn't see text in the wrong order, or formulas that Docling didn't label.
- MinerU's licence asks for a visible credit if I offer LawClerk as an online service.
- Not covered: 12 Excel files, and cases whose only text is the saved web page.

## Checks
- Unit tests with small made-up inputs, no models: sorting, both checks, contents lists, hyphens, the cache.
- On the real files:
  - `BK6-23-072_beschaffungskonzept.pdf` page 10 is flagged, and MinerU's version is kept (Docling lost 105 characters, MinerU none);
  - page 5 of the same file isn't flagged;
  - `bk622128_anlage2.pdf` page 34 goes to MinerU;
  - every PDF page has a chunk, or is listed in the log as a page without text.

## Addition: crossed-out text (31-12-2026, accepted and built)
Context:
- About 65 PDFs show changes by crossing out the old text, on about 2,000 pages. My chunks contained it as if it were valid.

Decision:
- Crossed-out text is removed before Docling or MinerU reads the page. The PDF in `data/raw` never changes.
- New field `crossed_out` (true or false) on each page and chunk. True means: this page had crossed-out text, check the PDF.
- A letter is crossed out if a thin line runs through its middle. The line must hit at least 80% of the letters it covers and end about where the text ends, which leaves out underlines, table borders and fraction bars.
- There is no minimum length, because small changes matter most ("bis 12:00 Uhr" became "bis 11:00 Uhr", until 12:00 / until 11:00).
- A piece of text that is only partly crossed out is split, and each valid letter stays in its exact place.
- Hidden text doesn't count. In scans it caused false hits.
- A page with crossed-out text goes to Docling first, even if only an image is left. That image is mostly a deleted diagram, and MinerU would read it as valid text.
- The line is covered in white, because MinerU reads a leftover line as "____".
- Safety check: if removal loses too much valid text (same rule as lost text), the page is read unchanged, still marked, and named in the log.
- A page with only crossed-out text gets no chunk and is listed in the log like other pages without text.
- The 82 affected PDFs (5,858 pages) are read again once, by removing their cache files.

Alternatives:
- Only mark: simplest, but LawClerk could still quote a deleted rule.
- Keep the deleted text in its own field: helps with "what changed?", but nothing needs it yet.

Consequences:
- There are now 21,837 chunks, and 2,000 of them have the mark. 158 pages have no text left and lost their chunk.
- On 11 pages, mostly tables, the sentences are scrambled: Docling takes the gap left by the removed text for a column border. No letters are missing, so my lost-text check doesn't notice. An example is `BK7_16_142_Anlage 1.pdf` page 44.
- 18 of 840,250 crossed-out letters are left on 2,216 pages, without the four pages below.
- Four pages fail the safety check, so their crossed-out text is still in the chunk: page 1 of 3 files (BK6-16-290, BK6-17-144, BK6-21-023) and page 10 of a second file in BK6-21-023.
- About 15 pages in other files lose a few valid letters ("Gas" becomes "as"), because a line touches them. Some diagram labels are lost the same way.
- Diagrams crossed out with a diagonal line aren't detected. If MinerU reads such a page, the deleted words are in the chunk.
- About 14 pages keep only scraps, like the vertical column headers of a deleted table.
- Two contents lists aren't recognised any more and became chunks (BK6-24-174 and BK6-24-210).
- Not found: crossed-out text in scans, and deletions in margin bubbles (3 English files in BK6-17-021).
- A file with changes nearly repeats its clean version, so search can find both.
- Many of these files are drafts. The mark doesn't say whether the remaining text is valid law.

Checks:
- Unit tests with small made-up PDFs: crossed out, underlined, table border, fraction bar, one text piece that is half crossed out, a page that is all crossed out.
- On the real files: the 19 files with a clean version ("Lesefassung") match it much better than before. In one (`Anlage2b_WiM_Teil2.pdf`) more words are missing than before, but its new table is complete: the deleted one had hidden the difference.
- None of the 3,642 pages without crossed-out text changed.

Later:
- The page cache doesn't notice when my reading rules change, so old pages stay until I delete them. A rules version in each cache file would fix that. The cost is a full run of about 5 hours after each change.
