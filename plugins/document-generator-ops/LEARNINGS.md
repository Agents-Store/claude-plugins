# Learnings

## 2026-09-26 — plugin: renamed from `document-generator` to `document-generator-ops`

**Problem:** The name carried no process suffix, so it did not say who the plugin is for. It was one of twelve first-generation plugins created before the `{tool}-{process}` convention.
**Fix:** Renamed to `document-generator-ops` — business documents (proposals, invoices, contracts, NDAs) for business users. Directory, `plugin.json` and the marketplace entry changed together; the marketplace `renames` map points `document-generator` at `document-generator-ops`, so installed copies follow the new name (Claude Code 2.1.193+). Major version bump: command and agent namespaces change from `document-generator:` to `document-generator-ops:`. The glob every command uses to find its own scripts (`**/document-generator/scripts/...`) now names the new directory — the old pattern would match nothing after the move. The user-data directory `~/.document-generator/` keeps its name on purpose: renaming it would orphan every existing user's preferences and logos.
**Root cause:** Created before the naming convention existed; never revisited.
**Severity:** Minor

## 2026-09-27 — document-templates: example company name was a real studio

**Problem:** The `companyInfo.name` example in the field table used the author's own studio name.
**Fix:** Replaced with the fictional `Northwind Studio`.
**Root cause:** Example filled in from real data.
**Severity:** Minor

## 2026-10-03 — plugin: current lock, `${CLAUDE_PLUGIN_ROOT}` paths, honest pandoc note (3.1.0)

**Problem:** The lock trailed upstream by two to five minor versions (docx 9.6, pdfkit 0.15, Playwright 1.59); `check_deps.js` reported "Playwright Chromium browser not installed" on every normal install and demanded the unused `pdf-lib`; commands found their scripts with a Glob from the project directory, which never reaches an installed plugin in `~/.claude/plugins/cache`; the docs promised that the pandoc engine gives a DOCX matching the PDF; `rules/CLAUDE.md` (the onboarding, data-collection and output-location rules) was never loaded because Claude Code does not read a plugin's `CLAUDE.md` and has no `rules/` component.
**Fix:** Lock moved to docx 9.8.x, pdfkit 0.20.x, Playwright 1.63.x (`engines.node >= 20`, `pdf-lib` removed, `pdf-parse` pinned `~1.1.4`). `check_deps.js` asks Playwright for its real Chromium path and, failing that, tries a headless launch; it also reports Node < 20 and no longer lists `wkhtmltopdf` (deprecated in pandoc; Typst added to the `convert.sh` chain). Commands, agent and skills use `${CLAUDE_PLUGIN_ROOT}` and call scripts without `cd`. Pandoc is documented as structure-only (it drops CSS; the look comes from `assets/reference.docx`). The rules moved into the `document-rules` skill. `waitUntil: "networkidle"` became `load` plus `document.fonts.ready`; the DOCX logo type is detected from magic bytes instead of always `png`.
**Known limits (documented, not fixed):** `read_pdf.js` stays on pdf-parse 1.1.4, which cannot read PDFs from `engine: "pdfkit"` ("bad XRef entry"; the same on pdfkit 0.15.2, Playwright PDFs are fine) — pdf-parse 2.x reads them but changes the API, migration pending. `npm audit` reports 2 high (pptxgenjs 4.0.1 -> image-size, denial of service on crafted images); the only offered fix downgrades pptxgenjs, so it stays.
**Root cause:** The first generation of the plugin was written against a snapshot and never re-verified; the pandoc claim was never tested, and path variables did not exist yet.
**Severity:** Minor

## 2026-12-02 — refresh: dependency lock current, `read_pdf.js` on pdf-parse 2.x (3.1.9)

**Problem:** The lock trailed upstream: docx 9.8.1 (latest 9.16.2), pdfkit 0.20.2 (0.21.0), Playwright 1.63.0 (1.65.2). `read_pdf.js` stayed on pdf-parse 1.1.4, which cannot read PDFs from `engine: "pdfkit"` ("bad XRef entry"), and the agent doc told users so.
**Fix:** Lock moved to docx 9.16.2, pdfkit 0.21.0, Playwright 1.65.2 and pdf-parse 2.4.5; none of their breaking changes touch the generators (the Playwright ones concern the test runner and the API request context, the docx ones are id-numbering and schema-order fixes). `read_pdf.js` uses `new PDFParse({ data })`, `getText({ pageJoiner: "" })` (no page markers, same text shape as 1.x), `getInfo()` and `destroy()`; checked on a pdfkit PDF and a Playwright PDF, output keys unchanged. pdf-parse 2.x needs Node 20.16+ (not 21) or 22.3+, so `engines` and the Node check in `check_deps.js` say so. A new Playwright minor needs its own Chromium build: `check_deps.js` reports it as missing and lists `npx playwright install chromium`. `npm audit` still reports the pptxgenjs 4.0.1 -> image-size advisory (pptxgenjs 4.0.1 is still the latest release; the only offered fix downgrades it).
**Source:** npm registry (docx 9.16.2, pdfkit 0.21.0, playwright 1.65.2, pdf-parse 2.4.5), the docx releases, the pdfkit changelog and the Playwright release notes for 1.64 and 1.65 (checked 2026-12-02).
**Severity:** Minor

## 2026-12-10 — refresh: Playwright lock on 1.66.0 (3.1.10)

**Problem:** The lock trailed upstream by one minor: Playwright 1.65.2 (latest 1.66.0, released 2026-12-10).
**Fix:** `package.json` and `package-lock.json` moved to Playwright 1.66.0. The release's one breaking change (`locator.waitForFunction()` now awaits a promise returned by its predicate) and its other additions (test-runner retries, project web servers, `locateOnlyVisible`, MP4 screencasts) do not touch the generators, which use only `chromium.launch`, `page.setContent`, `page.evaluate` and `page.pdf`. As with every Playwright minor, the new version needs its own Chromium build: `check_deps.js` reports it as missing and lists `npx playwright install chromium`.
**Source:** Playwright 1.66.0 release notes and the npm registry (checked 2026-12-10).
**Severity:** Minor

## 2027-01-01 — refresh: docx 9.24, pdfkit 0.22, Playwright 1.66.1, real Node floor (3.1.11)

**Problem:** The lock trailed upstream: docx 9.16.2 (latest 9.24.0), pdfkit 0.21.0 (0.22.0), Playwright 1.66.0 (1.66.1). The declared Node floor (20.16+ or 22.3+) was too low: pdfkit loads ES modules through `require()`, so on Node 20.16-20.18 and 22.3-22.11 `engine: "pdfkit"` failed with `ERR_REQUIRE_ESM` while `check_deps.js` reported `ready: true` (same with pdfkit 0.21.0).
**Fix:** Lock and `package.json` moved to the current releases. `engines`, `check_deps.js` and the agent doc now say Node 20.19+ (not 21) or 22.12+, checked by loading the libraries on 20.18.3, 20.19.0, 22.11.0 and 22.12.0. The generators need no code change: every JSON example in the skills renders. One visible difference: since docx 9.19.0 a single line break inside a text run is a real line break in Word (before, it showed as a space), so lettered lists in contract clauses now stay on separate lines. Playwright 1.66.1 ships a new Chromium build even though it is a patch release: `check_deps.js` reports it as missing and lists `npx playwright install chromium`.
**Source:** https://github.com/dolanmiu/docx/releases (9.17.0-9.24.0), https://github.com/foliojs/pdfkit/blob/master/CHANGELOG.md (0.22.0), https://github.com/microsoft/playwright/releases/tag/v1.66.1, the `engines` fields in the npm registry (checked 2027-01-01).
**Severity:** Minor
