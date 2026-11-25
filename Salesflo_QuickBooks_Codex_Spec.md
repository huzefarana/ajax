# Salesflo → QuickBooks Desktop: implementation specification

Prepared 14 November 2026. This file is both a project specification and a prompt for Codex. Build phase 1 now; defer real QuickBooks writes until compatibility and accounting questions are resolved.

## 1. Goal and confirmed business rules

Automate daily customer sales entry from the user's authorized Salesflo web account into their local Windows QuickBooks Desktop company file.

- Reported product: QuickBooks Accountant 2018. Exact edition, release, country version, architecture and SDK compatibility are NOT yet confirmed.
- One Salesflo bill becomes one QuickBooks invoice. Never aggregate bills by customer or date. Multiple bills for one customer on one day remain separate.
- Preserve source invoice reference, customer, business date, SKU lines, quantities and accounting amounts once their meanings are verified.
- Existing customers/items must be explicitly mapped; do not silently create new records or accept fuzzy matches automatically.
- Salesflo web extraction has been demonstrated through supplied responses. Live authenticated fetching, login automation and QuickBooks connectivity have NOT been demonstrated.

## 2. Proposed implementation

Python application on the Windows PC that runs QuickBooks. Begin with a CLI; add a small Tkinter desktop interface later. No cloud backend is necessary initially.

Suggested components:

| Component | Choice |
| --- | --- |
| HTTP | requests.Session, explicit timeouts, bounded retry/backoff |
| HTML | BeautifulSoup4; parse markup, never execute supplied scripts |
| Storage | SQLite via standard library sqlite3; schema migrations |
| Money | decimal.Decimal; never binary floats for calculations |
| CLI | argparse or a similarly small dependency |
| QuickBooks adapter | Interface plus fake adapter initially; proposed Windows SDK/qbXML/COM adapter using pywin32 after verification |
| Tests | pytest, offline fixtures and fake adapter |
| Later packaging | PyInstaller, after Windows integration is proven |

Keep Windows-only imports out of parser and domain modules so offline development works on Linux/macOS too. Web Connector is an alternative architecture if the eventual deployment requires it, not a phase-1 dependency. Do not install an arbitrary SDK version or assume 32/64-bit compatibility.

## 3. Confirmed Salesflo endpoints

Base origin: https://santex.salesflo.com

### List invoices

URL:

```text
/OB/grid/?type=Data&m=Distributor_Invoices&conditions=
```

User observed these form fields:

```text
_search=false
nd=1794619488426
rows=20
page=1
sidx=InvoiceId
sord=desc
```

HTTP method has NOT been supplied. Inspect the actual DevTools Request Method before live use; form fields suggest POST but this is unconfirmed. Make method configurable rather than presenting a guess as established behavior. `nd` appears to be a millisecond cache-busting timestamp; its necessity is unverified. `conditions` is empty; date-filter syntax is unknown. Do not invent SQL-like conditions or parameter names.

Observed JSON shape:

```json
{
  "page": "1",
  "total": 5,
  "records": 100,
  "rows": [{
    "id": "6481511",
    "cell": [
      "6481511",
      "Al Hamd Enterprises - GT D&T - CD000181 [ D0191 ]",
      "D0191INV21401",
      "D0191LF2568",
      "Wed - Liaquatabad - Najam - Even Weeks",
      "Sana Medical Store",
      "N00000000981",
      "Muhammad Najam   [D0191OB5]",
      "11 Nov 2026",
      "13 Nov 2026 08:32:36 PM",
      "2792.5922695883",
      "Open",
      null,
      ""
    ]
  }]
}
```

This is an illustrative single-row fixture preserving the observed pagination metadata, not a complete page. The actual pasted page had 20 rows. Distributor text can contain a nonbreaking space; normalize whitespace for display/matching, retain original source values.

| Index | Interpretation |
| --- | --- |
| 0 | Internal invoice ID |
| 1 | Distributor label/code |
| 2 | Invoice number |
| 3 | Load-form reference |
| 4 | PJP/route description |
| 5 | Store/customer name |
| 6 | Store/customer code; preferred mapping key |
| 7 | Booker label/code |
| 8 | Apparent business/bill/order date; exact meaning needs column-header confirmation |
| 9 | Apparent created/posted timestamp; exact meaning/timezone needs confirmation |
| 10 | Invoice amount as decimal string |
| 11 | Status; observed Open; import eligibility unresolved |
| 12–13 | Unknown; preserve without assigning meanings |

Treat `total` as reported page count, subject to response validation. Fetch all pages; do not treat `records` as page count. Deduplicate returned IDs. Handle changing lists during collection: persist what was discovered, refetch the leading page with bounded reconciliation, and make repeated collection safe. Never stop solely because an invoice ID is lower or one date is older; sorting is by ID, and late entries exist. Stop safely with an incomplete-run report on pagination loops, malformed responses or configured limits.

### Invoice details

```text
/OB/grid/?type=Details&m=Distributor_Invoices&action=ViewRecord&id=6481511
```

Returns an HTML fragment with invoice metadata and an item table, not JSON. An authenticated request is expected but exact cookies/CSRF requirements are unverified.

Supplied file: `salesflo.html`. Ask the developer to place the supplied attachment in `tests/fixtures/salesflo_invoice_details.html`; do not fabricate a production capture if absent. Initial conversation attachment path (environment-specific): `/workspace/scratch/bbbddce4f8b7/upload/salesflo.html`.

Observed metadata uses `.FieldTitle` / `.FieldValue` elements such as `FieldTitle_2` and `FieldValue_2`. Prefer pairing labels with values; maintain a tested fallback for this captured layout and fail clearly if required fields disappear. Details include customer name, invoice number, added/updated times, total, distributor and booker/delivery labels. No stable customer code was found in this detail fragment; join it from the list using source ID.

Item table columns: serial number, SKU description/code, Units, Item Price Exclude Tax, Item Price Tax, Item Price With Tax, Total.

Observed actual lines:

| SKU code | Description | Units | Price with tax | Line total |
| --- | --- | ---: | ---: | ---: |
| SKU00833 | DY Ultra Cottony L 28 x 8 | 6 | 127.08 | 685.0986230412 |
| SKU00835 | DY Ultra Cottony XXL 28 x 7 | 6 | 127.08 | 685.0986230412 |
| SKU00837 | DY Maxi L 28 x 10 (Gold) | 7 | 145.23 | 857.65857628972 |
| SKU00852 | TT MBS L 36x6 | 6 | 108.92 | 564.7364472162 |

The HTML contains 100 numbered rows, only four populated; remaining rows are empty/hidden placeholders. Skip blank rows, exclude footer/header rows, and validate nonblank incomplete rows instead of silently discarding them. Extract SKU codes from bracketed descriptions. Missing/ambiguous SKU codes block automatic mapping.

## 4. Accounting uncertainties: preserve and block, never guess

- First line: 6 × 127.08 = 762.48, but reported total is 685.0986230412. Discount, price basis, unit conversion or another adjustment is unresolved. Do not infer a discount percentage or derive an authoritative unit price by division.
- Header total: 2792.5922695883. Footer `divGrandTotal`: 2792.60. These differ; normal two-decimal rounding of the header would be 2792.59. Preserve both.
- Preserve source numeric strings and Decimal values. Quantities must support Decimal rather than integer-only assumptions.
- Currency, tax configuration, discount behavior, rounding rules and whether Units means packs/pieces/cartons require confirmation. Do not reuse an older carton-only requirement from an unrelated Excel workflow.
- Never silently replace source totals with quantity × displayed rate, or force a balancing line into QuickBooks.
- Status eligibility (Open/closed/cancelled), returns, credit notes and revisions are not yet specified. Capture status; block real posting until rules are confirmed. No automatic payments or credits.
- List date 11 Nov differs from creation timestamp 13 Nov for the same sample. Store both separately. User timezone is Asia/Karachi, but Salesflo timestamp timezone is unverified; keep source-naive timestamps until confirmed. Make reporting date basis explicit and configurable; do not silently choose a posting date.

## 5. Data and sync design

Suggested tables: source_invoices, source_lines, customer_mappings, item_mappings, sync_attempts, sync_runs, schema_version.

- Scope records by source origin + distributor + invoice ID. Invoice number is a human reference, not the only identity key.
- Store original list/detail responses locally with restrictive permissions where practical; never put live customer data or session secrets into Git. Include sanitized fixtures in tests.
- Record raw payload hash and parsed canonical hash to detect changes; ignore volatile fetch timestamps in canonical hashes.
- Store source date fields, status, totals, parse/validation issues, fetched time, mapping versions, target company identity and QuickBooks TxnID/EditSequence after confirmed success.
- Mapping keys: distributor/store code → QuickBooks customer ListID; distributor/SKU code → QuickBooks item ListID. Scope mappings and imported status to the target company file, not globally. Item unit conversion is explicit when needed.
- Suggested states: fetched, needs_mapping, needs_review, ready, posting, imported, failed, outcome_unknown, source_changed. Implement documented allowed transitions. Phase 1 can preview candidates but all real-posting gates remain enforced.
- Do not mark imported before QuickBooks confirms success. Keep failures per invoice and allow other valid records to continue.
- After a crash/timeout with uncertain write outcome, reconcile against QuickBooks before retrying. A local success table alone cannot prevent duplicates.
- Retain source reference in a supported QuickBooks field, chosen after version/field-limit checks. Do not assume invoice reference numbers are unique or long enough. If lookup is ambiguous, block for review.
- Already-imported source changes become source_changed and need review; do not automatically modify or delete QuickBooks transactions.
- Enforce one writer per company file/app database, including protection against two app instances.

## 6. Authentication and operational behavior

Initial live mode may accept a session through a local, Git-ignored configuration file. Do not request cookies in chat or hardcode credentials. Prefer Windows Credential Manager for persistent secrets later. Login/CSRF/session renewal behavior must be discovered from authorized use; never bypass login challenges.

- Detect redirects or login HTML even if HTTP status is 200; report session expired rather than parsing it as an empty invoice list.
- Redact Cookie, Authorization, passwords and CSRF values from logs/errors.
- Verify TLS, use bounded timeouts and modest sequential request rates, retry read operations for transient failures only.
- Never retry a QuickBooks write blindly. Never write directly to a .QBW database file or automate typing into QuickBooks as the default.
- Do not enumerate guessed IDs: use only IDs returned by the authorized account's invoice list.
- Local database/backups contain business data; document locations, retention and recovery.

## 7. Architecture and phase-1 deliverables

Suggested layout (adjust to repository conventions):

```text
src/salesflo_qb/
  cli.py
  config.py
  domain.py
  salesflo/client.py
  salesflo/parsers.py
  storage.py
  validation.py
  mappings.py
  sync.py
  quickbooks/base.py
  quickbooks/fake.py
tests/fixtures/
tests/
README.md
pyproject.toml
.gitignore
```

First milestone must work without Salesflo credentials or QuickBooks installed:

1. Parse captured JSON list and HTML detail fixtures into typed domain records.
2. Persist records idempotently in SQLite.
3. Preview invoices with original amounts, both source dates, mapping status and validation findings.
4. Import/export mapping templates as CSV with formula-safe export handling and explicit IDs; no automatic fuzzy acceptance.
5. Produce a dry-run JSON/CSV report, clearly marked NOT IMPORTED; do not claim a mock result is a real QuickBooks transaction.
6. Implement adapter interface and fake adapter for read/query/add/reconcile behaviors; defer production COM implementation.
7. Add optional configured live fetch behind an explicit command; fixture demo must remain the default documented first run.
8. Document Windows setup, unresolved questions, and exactly what is and is not functional.

Possible CLI commands (design suggestions, not fixed API): `demo`, `fetch`, `preview`, `mappings import`, `mappings export`, `dry-run`. Do not expose real `sync` until the production adapter and posting gates exist.

## 8. Meaningful acceptance tests

- Captured detail fixture produces exactly four lines; no placeholder/footer lines.
- All numeric source precision survives storage and retrieval; discrepancies generate review issues.
- Customer code/SKU survive joins and whitespace normalization.
- Multi-page collection, duplicate IDs, empty lists, malformed rows, invalid JSON and session-expiry HTML are handled explicitly.
- Two collection runs do not duplicate invoices; source changes are detected.
- Late-created invoices preserve different business/creation dates; no silent exclusion by ID ordering.
- Missing mappings, unknown units/tax/status/date rules and amount mismatches block real-post readiness.
- Fake adapter simulates success, failure and success-with-lost-response; reconciliation avoids a second create.
- Mapping and duplicate history for one target company cannot leak into another.
- Offline demo runs without Windows-only libraries or network access.

## 9. Later milestones and information needed

Milestone 2: verify Windows + exact QuickBooks release/region/bitness and official SDK support; connect read-only, identify company, retrieve customers/items. Test one approved invoice in a backup/test company only after amount/unit/date/status rules are resolved.

Milestone 3: desktop interface with date selection, source-date basis, invoice preview, mapping editor, import results and retry/reconciliation. Schedule only after manual operation is reliable; Windows machine availability and session expiry must be handled.

Information to obtain later (not blockers for offline phase 1):

1. Exact QuickBooks product/release/country, Windows version and company-file setup.
2. Salesflo list request HTTP method and any required request headers/CSRF behavior, supplied locally without exposing secrets.
3. Date-filter request capture and list column labels.
4. One corresponding Salesflo printed bill and manually entered QuickBooks invoice to resolve discount/tax/units/rounding, date and reference rules.
5. Customer/item mapping examples or read-only QuickBooks exports; currency and units.
6. Which statuses count as final sales, and how cancelled/changed bills and returns are handled.
7. Desired schedule and historical start date, once automation is ready.

## 10. Instructions to Codex: start here

Read this specification and inspect the existing repository before editing. Implement phase 1 completely using the supplied capture when available. Keep external integrations behind interfaces, make unresolved accounting rules visible, and default to offline dry-run operation. Do not wait for the exact QuickBooks version to build the parser, storage, mapping and preview layers. Do not fabricate live integration success or resolve unknown accounting rules through assumptions. Run the meaningful tests above and document results and remaining blockers. Do not add a web frontend, cloud deployment or scheduling until the extraction and validation foundation works. Do not post to a real company file during this milestone.

Official integration references for later verification:

- https://developer.intuit.com/app/developer/qbdesktop/docs/get-started
- https://static.developer.intuit.com/resources/QBSDK_ProGuide.pdf
- https://static.developer.intuit.com/output_html/qbdesktop/docs/get-started/get-started-with-quickbooks-web-connector.html

These references establish integration options, not verified compatibility with the user's specific 2018 installation.
