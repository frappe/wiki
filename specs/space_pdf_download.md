# Download a Whole Space as One PDF

Date: 2026-12-07
Issue: https://github.com/frappe/wiki/issues/1003
Status: **Implemented & verified** on wiki.localhost (Frappe develop, Chrome) and wiki15.localhost (v15, wkhtmltopdf).

## Goal

Readers can already download one page as a PDF. Let them download the whole
space as one PDF: every published page, in sidebar order, with the hierarchy
visible.

Maintainer constraint on the issue: build the PDF in the background, and cache
it with correct invalidation.

## Semantics

- Same gate as the page PDF: the space is published, the reader can read the
  space, and the space has `allow_pdf_download` on. No new setting.
- Pages: every published, non-external page in the space's public tree
  (`get_public_wiki_tree`), in sidebar order. Empty groups are already dropped
  by that tree.
- Layout:
  - First sheet: space name, export date, and a nested table of contents that
    links to each page. Groups show as unlinked headings.
  - Each page starts on a new sheet and looks like the single-page PDF:
    breadcrumb, title, last updated, content.
  - Footer: continuous "Page X of Y".
- One cached file per space, shared by every reader of the space. Access is
  space-level, so every reader would get the same bytes.

## Cache and invalidation

- The file is keyed by a fingerprint of its inputs: the app version, the
  space name, the public tree (titles, routes, order, nesting) and each
  page's `modified`.
- Every write that can change the PDF moves one of those inputs, including the
  raw `set_value` content merges, which update `modified`. So there is no
  invalidation hook: a stale file is simply never looked up again.
- Files live in `private/files/wiki-space-pdf/`, named
  `<space digest>-<fingerprint>.pdf`. A new build deletes the space's older
  files. Deleting the space deletes its files after commit.
- A failed build is remembered for 10 minutes, so polling does not relaunch it.

## Flow

1. Reader clicks "Download space" in the page actions menu.
2. `POST wiki.api.space_pdf.download_space_pdf` with `space`. POST, because
   a missing file queues a build, and a GET skips the CSRF check:
   - file for the current fingerprint exists: respond with the PDF;
   - else: enqueue `build_space_pdf` on the `long` queue and respond
     `202 {"status": "building"}`. Only the first request for a fingerprint
     enqueues: it claims a Redis key with `SET NX` (10 min).
     `enqueue(deduplicate=True)` is not atomic: readers who click at once each
     delete the finished job, and one of them gets a 500.
   - failure remembered: throw, so the client stops polling.
3. The menu item shows "Preparing…" and polls every 2 s until it gets the PDF,
   for up to 10 minutes.
4. On failure the row says "Download failed. Try again." and the menu stays
   open. The reader has no `frappe.show_alert`, so the old page-download alert
   never showed; both download rows now use this.

## Plan (tracer bullet)

### Phase 1: Render
- `Standard Wiki Space` print format on Wiki Space. Move the page print styles
  and page block into a shared include so both formats render pages the same.
- `WikiSpace.before_print` collects the pages and the contents list.

### Phase 2: Cache and background build
- `wiki/api/space_pdf.py`: fingerprint, cache path, build job, endpoint.
- Clear the files when the space is deleted.

### Phase 3: Reader UI
- "Download space" item in the page actions menu, with polling.
- `page_action_used` gets the `download_space` action.

### Phase 4: Tests
- Unit: access gate, 202 then PDF, fingerprint moves on page edit and reorder,
  unpublished pages left out, order and nesting in the rendered HTML.
- E2E: click "Download space" and receive a PDF.

## Progress

- Phase 1 and 2: `Standard Wiki Space` print format, shared
  `templates/wiki/print/{styles,macros}.html`, `wiki/api/space_pdf.py`.
  Titles in the print templates are now escaped.
- Phase 3: "Download space" row, `runDownload` shared by both rows,
  `download_space` telemetry action.
- Phase 4: `wiki/tests/test_space_pdf.py` (9 tests, each guard checked by a
  temp revert), `e2e/tests/space-pdf-download.spec.ts` (3 tests). The E2E mocks
  the PDF bytes because CI has no server-side Chromium.
- Measured: 70 pages build in 2 s (7.6 MB); 1000 pages in 45 s (126 MB).
- Retest over HTTP as Guest, worker included: 300 pages in 8 s (609 sheets,
  31 MB), 500 pages in 16 s (1014 sheets, 51 MB). A cache hit answers in
  about 70 ms. An edit rebuilds and deletes the old file. Ten readers clicking
  at once got 500s from `deduplicate=True`; with the `SET NX` claim, 30
  requests all answered 202 and ran exactly one build per edit.
- Docs: `docs/reading/download-as-pdf.md`. The `download-pdf` screenshot still
  shows the menu with one Download row and needs a retake.
