# Salesflo → QuickBooks Desktop, phase 1

Local application for collecting, reviewing and importing Salesflo invoices.
**QuickBooks writes occur only through `post-invoice --execute` or the desktop
screen's Import selected button.** Fetching and previewing do not write to QuickBooks.
There is no unattended sync, login automation, scheduling or cloud service.

Each Salesflo bill remains a separate invoice. All numeric source values are stored
as strings and exposed as `Decimal` values for calculations. No amounts, discounts,
units, taxes or posting dates are invented to make an invoice balance.

## Multiple businesses

One installation supports multiple saved businesses. In the desktop screen, use
**Add business**, enter a business name and its Salesflo subdomain (for example
`santex` for `https://santex.salesflo.com`), and optionally enter its QuickBooks
company-file path. Connect QuickBooks and sign into Salesflo for that business.
Use the **Business** dropdown to switch. Switching clears the current preview and
selection; connect to the selected business's QuickBooks company and fetch again.
By default each bill creates a separate customer invoice. After connecting to
QuickBooks, choose **Cash sales**, enable **Combine cash bills by loadform**,
select the existing cash customer and save. Fetch again. This setting applies
only to the selected business and QuickBooks company file.

With grouping enabled, the invoice report's **Total Credit Amount** determines
routing by assumption. Zero groups cash bills under the loadform number. A
positive value posts the full individual invoice to its mapped customer.
Missing, ambiguous, negative or invalid values require review. Some Salesflo
templates omit this field. The app never infers cash from the report title.
Both routes create invoices only. No payment is recorded.

Select a cash row to review its bills and combined lines. Match existing items
for the group. Products retain separate rates and tax categories stay separate.
Include all listed Serviced bills for the loadform in the date range. An
unclassified member holds the cash group. Import rechecks membership, reports,
customer and item mappings. Every included bill shares the group's transaction
ID. Late additions to a posted cash group require review.

**Add business** includes a distribution margin percentage. After fetching, select
an invoice and choose **Create missing…** beside **Match customer / items…** to
create and map its missing customer and inventory SKUs. Manual matching remains
available. Existing mappings are always reused, including mappings whose target
is missing/inactive (these require manual review, never automatic recreation).
New customers use the Salesflo name and customer ID and start with zero opening
balance. Long names are shortened to QuickBooks' limit with an ID suffix; the
source ID is also stored in AccountNumber. New inventory item names are the SKU
codes, with the source product descriptions on their sales/purchase details.

New SKU sales prices use the invoice's tax-exclusive TP per piece, cross-checked
against the invoice detail view. Purchase cost is TP × (1 − margin / 100), rounded
to two decimals: Rs120 at 11% gives Rs106.80. This reads invoice prices, not a full
current product/customer master. Carton quantities and unverified conversions
block automatic creation. Choose an existing active Inventory Part without a
unit conversion set to copy its income, COGS, inventory asset accounts and sales
tax code. Stock quantities and opening inventory values are not imported.

The creation dialog also lets existing businesses save their margin. Creation is
limited to the focused invoice and does not post it. Discount/advance-tax items
still require manual matching. Each confirmed ID is saved immediately; reruns
skip saved mappings. The SDK bridge checks the company and queries an exact name
before adding; an existing record is reused only if its requested fields agree,
otherwise manual matching is required. No existing records are modified. This
separate SDK application is named **Salesflo QuickBooks Catalog Creator** and
needs QuickBooks write authorization when the user runs creation.

Advance tax is read from each invoice report. Reports without an advance-tax
column do not require an advance-tax mapping or create a QuickBooks tax line.
Reports with an ATL/Non-ATL column retain their tax mapping, supported-rate and
amount checks, including when the displayed tax amount is zero. Missing tax
columns never disable invoice-total reconciliation or other tax checks.

Printed reports are recognized by their headers, independently of the business
name or subdomain. The detailed report and the compact ten-column piece-quantity
cash memo are supported. Both normalize to the same invoice fields and use the
shared mapping, duplicate and posting checks. Unknown layouts report their missing
and unrecognized columns instead of guessing field positions.

For the compact report, QuickBooks receives gross less the displayed discount,
not the whole-rupee printed total. For example, `2,049.16 - 341.53 = 1,707.63` is
imported as `1,707.63`; a printed `1,708` must agree with rounding that amount to
the nearest rupee (half up). Each displayed compact net/discount line must equal
the corresponding precise detail amount rounded to two decimals (half up). The
invoice discount must equal the rounded sum of precise discounts, the exact source
total must equal the sum of precise net lines and round to the calculated total,
and the detail footer must equal the sum of individually rounded net lines. This
can prove an accumulated difference exceeding one paisa without raising a blanket
tolerance. The proof is saved with the preview and recalculated before posting.
Original report columns and printed amounts remain in the review snapshot. This
does not widen rounding tolerances for the detailed template. Compact cartons,
free units and nonzero Special TO remain blocked.
Order date/status absent from the compact report are not invented: eligibility
comes from the freshly checked invoice grid, and its identity must agree with
the report and detail view.

Business profiles are stored in the `businesses` table in the shared
`review.sqlite3`. Cached invoices, lines, responses, mappings, import states,
attempts and runs carry a `business_id`. The existing shared `posting.sqlite3`
remains the posting ledger and also scopes its records by business. Databases are
shared across businesses, rather than creating a database per business. Each
business gets its own configuration and dedicated browser/session identity.

Existing records retain the reserved `legacy` business ID. Existing connection
settings are adopted as **Existing business** when their configuration is present.
The first upgrade of a populated version-one database saves a SQLite backup next
to it named `<database>.before-businesses.bak` before applying the transactional
schema upgrade. Keep this backup with the original configuration for recovery;
older app versions cannot open the new schema.

To inspect mappings, open `review.sqlite3` read-only in a SQLite viewer, select
`businesses` to find the business ID, then filter `mappings` by `business_id`.
The CLI accepts global `--business-id ID` before the subcommand to select a saved
business. Its default remains `legacy` for compatibility. Live commands still
require their explicit configuration/company arguments; these must agree with
the selected business. An explicit `--db` changes the review database only, not
the shared posting ledger.

## Install on Windows

Requires Python 3.11 or newer; the development environment uses Python 3.13.
Install Python with pip and venv support, then open a terminal in this folder.

PowerShell:

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[test]"
```

Git Bash:

```bash
py -3.13 -m venv .venv
source .venv/Scripts/activate
python -m pip install -e '.[test]'
```

Use `py -3` instead of `py -3.13` if you installed another compatible Python 3.
`venv` is included in Python; it does not need a separate pip install. If PowerShell
blocks script activation, run `.\.venv\Scripts\python.exe` in place of `python`.

## Saved data location and migration

The app now stores writable runtime data in:

```text
%LOCALAPPDATA%\SalesfloQuickBooks\
```

This contains `review.sqlite3` (cached invoices and reusable mappings),
`posting.sqlite3` (duplicate/import history), `desktop-settings.json`, the managed
`config.local.json`, `sessions/`, `browser-profiles/` and `backups/`. Other legacy
SQLite databases are preserved too. Program scripts and bundled assets remain in
the installation/project folder. GUI and CLI posting share the same per-user
ledger across application updates and installations.

On first GUI launch or use of the default runtime databases, the app initializes
this folder. If legacy saved data exists, close the old app and its dedicated
Salesflo browser first. Migration holds the old database locks, uses SQLite's
backup API (including committed WAL data), compares logical database fingerprints
and row counts, copies/verifies other files, and publishes the new tree only when
complete. The original files remain unchanged. A separate verified backup is kept
under `backups/legacy-<timestamp>/` in AppData, together with a `runtime-data.json`
migration record. Unknown pre-existing destination files are never overwritten.

Desktop settings are relinked to the managed configuration; the QuickBooks company
path and all customer/item IDs, transaction IDs and import states remain unchanged.
The browser-profile identity is preserved in the copied configuration, and the
protected session export is copied into `sessions/` without changing its contents.
Repeating startup/migration uses the current AppData files instead of restoring
stale project copies. Missing migrated import history blocks startup for review.

For an explicit migration from a legacy project folder:

```powershell
python -m salesflo_qb migrate-data --from 'C:\Old Project Folder'
```

Selecting an external configuration with Browse copies it into managed storage
and leaves its original intact. Explicit CLI `--db` paths remain explicit; default
review storage is `salesflo.sqlite3` in AppData, and `--db` never redirects the
production posting ledger. The development/test-only `SALESFLO_QB_DATA_DIR`
environment variable can override the runtime root; normal installations should
leave it unset so all copies of the app share the same user ledger.

Verification on 25 November 2026: **170 tests passed, 1 skipped**. The actual local
migration preserved four databases, two imported-invoice links, four reusable
mappings, the protected session and browser-profile identity. The new database
fingerprints matched the verified snapshots, and the protected session loaded.
No Salesflo or QuickBooks writes were performed during migration.

## Desktop daily-use screen

After the local Python environment is set up, double-click **Open Salesflo
QuickBooks.cmd** in the project folder, or run:

```powershell
.\.venv\Scripts\python.exe -m salesflo_qb gui
```

The desktop screen uses Tk, included with the standard Windows Python installation.
It runs network/SDK operations on one worker thread and updates Tk on its event
thread, so the window remains responsive while invoices are fetched/imported.

1. Open the intended company in QuickBooks. The app automatically checks the saved
   company on startup; on first use or after switching businesses, click **Connect QuickBooks**. The
   company-file field may be empty on first use to identify the open company;
   after that the saved expected path must match the open file.
2. Choose the Salesflo **Invoice Date** range (DD/MM/YYYY). **Today** and
   **Yesterday** fill both bounds. The default is today's Pakistan date.
3. Click **Fetch invoices**. Filtering uses grid column 9 (Invoice Date, including
   its source calendar date), not column 8 (Order Date) or the report's print date.
   The list request filters Salesflo status to **Serviced**; other statuses are
   excluded before detail/report requests. The date range is applied locally,
   with at most 100 pages of 100 records. Salesflo retains unfiltered pagination
   totals for status searches, so every reported page is checked, including empty
   filtered pages. Import rechecks status and allows only Serviced invoices.
   While fetching, **Fetch invoices** becomes **Cancel fetch**. Canceling stops
   further requests after the active request finishes or times out and clears the
   unfinished preview. You can then change the dates and fetch again. Canceling
   a fetch does not import invoices or change the saved login session.
4. For missing mappings, choose a row and click **Match customer / items**.
   Choose existing QuickBooks records from dropdowns, then **Save matches**.
   Reusable mappings are scoped by verified company path, Salesflo origin,
   distributor, kind and source code. ListIDs are stored in AppData's `review.sqlite3`;
   renamed QuickBooks records still resolve by ID. Mappings from the old CSV
   workflow can also be imported into that database using the same `QB:` company
   key. No fuzzy matches occur; missing records can optionally be created with
   **Create missing…** as described above.
5. Review product lines, discount, advance tax and total differences in the detail
   pane. **Ready** bills are selected by default. Click checkboxes, **Select all
   ready**, or **Deselect all**. Already imported/blocked bills cannot be selected.
6. Click **Import selected**. This is the action that authorizes creation of exactly
   those selected, eligible bills. The focused import button also supports Enter.
   Each selected bill is freshly fetched and compared with its reviewed snapshot;
   changed source data, mappings or target setup require another preview.
7. The screen shows Imported, Already imported, Failed, Needs review, or Outcome
   unknown. It records QuickBooks invoice/transaction IDs. **Stop after current
   invoice** finishes and records the active bill before stopping the remainder.

Successful older import snapshots can suggest customer/item IDs in the matching
dialog, but those suggestions become reusable mappings only after **Save matches**.
Two different tagged Salesflo bills remain separate even if customer and amount
match. An untagged manual invoice with the same customer/amount still blocks for
review. Uncertain writes stop the remaining batch and are never blindly retried.

The GUI shares AppData's `posting.sqlite3` and its single-writer lock with the CLI.
QuickBooks connection checks read only the company identity. A hidden read-only
PowerShell bridge reuses its request-processor connection while the app is open,
and releases each company session after reading so company switching and the
separate importer remain possible. Closing the app, switching businesses or
manually reconnecting closes the old bridge. A failed bridge is discarded and
the next fetch can reconnect; no invoice write is automatically retried.

Fetching caches customer/item lists in memory for up to five minutes per company.
Click **Connect QuickBooks** to clear that cache immediately after changing lists
in QuickBooks. Every nonempty fetch reads fresh invoice headers across the company
to preserve duplicate detection across dates and customers, then requests line
details only for potential matches. An empty Salesflo result skips those queries.
Creating missing records refreshes the lists immediately. Importing always reads
fresh customer/items, preferences and invoices, and the writer retains its final
in-session company and duplicate checks. Cached preview data never authorizes a write.

Its connection paths are saved in AppData's `desktop-settings.json`; browser-refreshed
session cookies use the protected session file described below. Changing company/session paths requires
reconnecting, and changing dates requires fetching again. No queued selection is
automatically resumed after restart. All existing single-invoice accounting gates
still apply: Service, Inventory Part or Non-inventory Part products, the supported report/tax layouts and rounding policies,
and the verified sales-tax-disabled QuickBooks setup. Unsupported bills remain
blocked for review. Missing mappings are handled in the screen.

Salesflo browser reconnect is available through the button described below. The
standalone installer remains later work. No session values are shown in the GUI.
This is a local desktop screen, not a hosted website.

### Connect / Reconnect Salesflo

Verification on 25 November 2026: **157 tests passed, 1 skipped**. Tests cover
protected-session round trips, cookie scope/rotation, canceled and rejected sign-in,
and clearing stale GUI selections without resuming imports. The installed browser
component also opened and closed a dedicated blank Chrome profile successfully.
Actual credentialed Salesflo sign-in must be completed by the user through the
button; no passwords were submitted and no invoices imported during these checks.

One-time setup requires Google Chrome and the optional browser component:

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[browser]"
```

No Playwright browser download is needed: this flow uses the existing Chrome
installation. In the app, click **Connect / Reconnect Salesflo**, then sign in
normally in the dedicated browser window. The app neither reads the login form
nor submits/stores a username or password. It waits up to ten minutes for the
browser to leave the login page on the configured Salesflo origin, then saves only
that origin's relevant, unexpired cookies. Connecting does not request or parse
the invoice list; invoice access is checked when you fetch invoices.

After the browser session is saved, the window closes and the app shows **Salesflo
connected**. This indicates a saved browser session; fetching verifies invoice access. Fetch
invoices again to review the selected account's data; old selections are cleared
and no import automatically resumes. If sign-in fails, the user closes the browser,
the connection is canceled, or the timeout expires, the previous saved API session
is retained. The app's **Cancel Salesflo connection** button stops the waiting flow.

Each configuration file/origin uses a separate app-owned Chrome profile under
AppData's `browser-profiles/`. It does not open or inspect the user's regular Chrome
profile. Use separate configuration files for different Salesflo accounts.

The verified cookie export is stored in AppData's `sessions/<profile-id>.salesflo-session`,
encrypted with current-user Windows DPAPI.
It retains cookie domain, path, expiry and secure flags. Only cookies relevant to
the configured Salesflo invoice endpoints are exported. Neither cookies nor
passwords are added to the invoice/mapping databases or shown in errors.

Config loading automatically uses this protected export for both GUI and CLI reads.
It takes precedence over legacy JSON cookies and Cookie/Authorization headers.
If a protected export exists but is invalid/expired, the loader requires reconnect;
it does not silently fall back to a potentially different legacy account.
The legacy JSON file is left unchanged, so an installation without a browser export
still supports the original manually configured session.

Back up the configuration and protected export along with the app's data. The
protected export is normally usable only by the same Windows user on the same
computer. For another computer/user, use Connect / Reconnect Salesflo again rather
than copying credentials or browser profiles. Source endpoint/method setup stays
in the existing configuration; this feature replaces manual session-cookie copying.

Verification on 25 November 2026: **125 tests passed, 1 skipped**, including GUI
selection/stale-date checks, invoice-vs-order-date filtering, company-scoped ID
mappings, selected-only imports, same-customer separate bills, changed previews and
uncertain-write batch stopping. A live **read-only** fetch for today's Invoice Date
returned zero invoices in the configured company. No new live batch import was run.
Native screenshot inspection was unavailable; widget construction and interaction
logic were checked through Tk tests.

## Offline first run

After installing dependencies, these commands require no network, Salesflo session,
Windows SDK libraries or QuickBooks installation. They also work on Linux/macOS
with a compatible Python environment.

```text
python -m salesflo_qb --db data/demo.sqlite3 demo
python -m salesflo_qb --db data/demo.sqlite3 preview --company DEMO-COMPANY
python -m salesflo_qb --db data/demo.sqlite3 dry-run --company DEMO-COMPANY --output reports/demo.json
python -m salesflo_qb --db data/demo.sqlite3 dry-run --company DEMO-COMPANY --format csv --output reports/demo.csv
python -m salesflo_qb --db data/demo.sqlite3 runs
```

The demo fixture is **synthetic**: invented customer/distributor/reference identities,
reconstructed markup and invented exclude-tax/tax values. The four SKU quantities,
displayed tax-inclusive prices, line totals and mismatching invoice/footer totals
illustrate the discrepancies recorded in the spec. It is not a production capture,
an actual imported invoice or evidence of Salesflo/QuickBooks connectivity.

The demo has one invoice and four lines. Rerunning it updates the same record.
Reports explicitly say `NOT IMPORTED`, include both source dates, original numeric
strings, mappings and all validation issues. `real_post_ready` always remains false.
JSON carries the full invoice structure; CSV carries invoice rows with line,
mapping and issue arrays as JSON cells. CSV values that could be spreadsheet
formulas are prefixed with an apostrophe. Read JSON for exact source string values.
Generated timestamps are UTC; source Salesflo timestamps remain source-naive.

Keep the demo database separate from databases for actual captures/live collection.
Report paths are overwritten when rerun; database and database-sidecar paths are
protected from exports.

## Load actual captures

The original `salesflo.html` attachment was **not present** when implementation
started. Put the supplied original at
`tests/fixtures/salesflo_invoice_details.html` to enable the real-capture test.
It is ignored by Git because it contains business data. Do not substitute the
synthetic fixture and call it a captured response.

For local collection, save a list response in a private location and put each detail
fragment in a directory named `<invoice-id>.html`, for example:

```text
data/captures/list-page-1.json
data/captures/details/6481511.html
```

```text
python -m salesflo_qb load --list data/captures/list-page-1.json --details-dir data/captures/details
```

`load` processes one captured list page and preserves all its discovered records.
If its pagination metadata says there are more pages, or a detail file is missing
or malformed, it returns exit code 2 and marks the run incomplete. Additional local
pages can be loaded separately; the CLI conservatively keeps each such partial-page
run incomplete. Use `fetch` for full live pagination and reconciliation. Successful
records survive failed runs; missing details remain visible as review blockers.

The detail parser recognizes a seven-column SKU table by column names, pairs
metadata labels with values, and supports the observed numeric ID fallback.
It skips blank numbered placeholders and known footer/header rows; populated
incomplete rows cause review issues. Layout or label changes may require parser
adjustment after seeing the original capture. HTML scripts are never executed.

## Customer and item mappings

### Read the open QuickBooks Desktop company

Keep the intended test company open in QuickBooks and log in as its QuickBooks
administrator for the first authorization. Run from the project folder:

```powershell
.\.venv\Scripts\python.exe -m salesflo_qb qb-inspect
```

QuickBooks may display an authorization dialog for **Salesflo QuickBooks Read Only
Inspector**. The application requests read-only access. Approve access while the
company is open; unattended access is not required. The command has a three-minute
timeout, including time spent waiting for authorization.

Output is JSON with the actual company-file path, company name, supported qbXML
versions, customer ListIDs/full names, and item ListIDs/full names/types. Item
account references, unit-of-measure set references and prices are included where
returned by QuickBooks. Numeric values stay strings. Review discount and advance-tax
item types and account references before designing invoice posting.

To check exact QuickBooks full names instead of listing all records:

```powershell
.\.venv\Scripts\python.exe -m salesflo_qb qb-inspect --customer "ZAMZAM STORE" --item "disc" --item "adv-tax"
```

Repeat `--customer` or `--item` as needed. Jobs and subitems require their full
parent-qualified QuickBooks names. Missing requested names produce exit code 2.
Without filters, all active and inactive records are paged (at most 100,000 of each
kind). A listing does not approve mappings automatically.

Only CompanyQuery, CustomerQuery and ItemQuery requests are sent. This command
does not open/create the local invoice database, save mappings, create customers or
items, or create/change invoices. The packaged Windows PowerShell COM bridge prefers
32-bit PowerShell for QuickBooks 2018, even with 64-bit Python. No Python COM package
or PowerShell execution-policy change is needed. The SDK request processor must
already be registered. Offline tests simulate responses; successful live inspection
must still be confirmed on the installed QuickBooks edition.

If QuickBooks returns `80040420` at BeginSession, inspection was not authorized.
Log in as the QuickBooks company administrator and review **Edit > Preferences >
Integrated Applications > Company Preferences** for this inspector. After allowing
access, rerun the command. No customer/item results are available from a denied run.

Intuit references: [connections and read-only authorization](https://static.developer.intuit.com/output_html/qbdesktop/docs/develop/connections-sessions-and-authorizations.html),
[Desktop SDK communication](https://static.developer.intuit.com/output_html/qbdesktop/docs/develop/communicating-with-quickbooks.html).

### Live invoice preview (no QuickBooks writes)

The `invoice-preview` command retrieves one bill from the authenticated Salesflo
invoice list, its seven-column detail view, and its commercial invoice report.
It then reads the open QuickBooks company and verifies the explicitly supplied
customer/item full names and company-file path. It never opens the local invoice
database, saves mappings, creates customers/items, or posts an invoice.

Example with **synthetic names**, to be replaced with verified local values:

```powershell
.\.venv\Scripts\python.exe -m salesflo_qb invoice-preview `
  --config config.local.json `
  --invoice-number DEMO-INV-001 `
  --company-file 'C:\Test\Sandbox.qbw' `
  --customer 'Synthetic Store' `
  --item 'SKU00001=Product One' `
  --item 'SKU00002=Product Two' `
  --discount-item disc `
  --advance-tax-item adv-tax
```

The report request is GET `/OB/invoice_reports/` with `reporttype=OrderingInvoicingReports`,
`report=InvoiceReport`, the numeric ID discovered in the invoice list, and
`reports_access=true`. It uses the existing local session and the same TLS,
redirect rejection, timeout, pacing and bounded retry rules as invoice collection.
The endpoint was confirmed by the user and exercised read-only on 25 November 2026.

This report parser supports the observed 18-column report with GST 18%, Further
Tax 4%, and either **ATL 0.50%** or **Non ATL 2.50%**, plus the Promotions Applied
table. The operator-confirmed advance-tax rules are ATL/filer 0.5% and
Non-ATL/non-filer 2.5%. The category comes from each invoice's column heading,
not customer-name matching or a permanently assumed customer classification.
Equivalent decimal formatting (0.5/0.50 and 2.5/2.50) is accepted. Unknown rates,
wrong category/rate pairs and ambiguous/missing tax columns are blocked for review.
Other tax/layout variants fail visibly for review. It keeps comma-formatted source
numbers and parses them with Decimal. The precise item-table footer supplies
discount and advance tax; rounded whole-rupee summary boxes are not used.

The preview and invoice detail pane show the category, percentage and precise
Salesflo tax amount. The same explicitly mapped advance-tax item may be used for
both categories; its amount is supplied per invoice. New QuickBooks invoice tax
lines include an ATL/Non-ATL percentage description. The importer checks the source
tax against the displayed invoice amount at that rate, with one paisa of rounding
tolerance; a larger inconsistency blocks posting rather than changing Salesflo's
amount. Existing imported invoices are not modified by this support change.

The one-paisa component-total policy applies to both the printed net total and
the detail-view footer. Differences remain visible in the preview; no balancing
line is inserted. Larger differences remain blocked. Read-only verification on
25 November 2026 confirmed an ATL source bill at 0.50% with tax 6.76 and a Non-ATL
source bill at 2.50% with tax 779.20. **137 tests passed, 1 skipped** after this
change, including ATL preview/posting, mismatched rates and footer rounding. No
new live QuickBooks invoices were posted during these checks.

The preview pairs numeric report product codes with numeric SKU suffixes, verifies
their rates/gross/net amounts against the detail view, and rejects ambiguous pairs.
QuickBooks mappings always come from explicit CLI full names, never fuzzy matching.
Products appear first, then the fixed discount amount and advance-tax amount.
These are proposed accounting amounts, not a validated InvoiceAdd payload.

Output includes the source dates, raw totals, promotions, response hashes, live
QuickBooks ListIDs, company-file identity and review issues. It preserves all
rounding differences without adding a balancing adjustment. Posting date stays
unselected, `real_post_ready` stays false, and duplicate checking is explicitly
marked as not performed. Confirm units, currency, tax/account assignments, dates
and manually entered invoices before using the separate posting command.

By default, preview inspects at most 10 list pages of 100 rows. `--max-pages` (up
to 100) and `--rows` (up to 1000) can be explicit. It requires a complete, consistent
list traversal and a unique invoice number, and rejects missing/inactive target
records or another open company. CLI exit code 0 means a complete preview, even
when review issues are present; code 2 means retrieval/identity/parsing failed.

### Guarded single-invoice posting test

`post-invoice` takes the same explicit source/target arguments as `invoice-preview`
and requires `--expected-total`. Without `--execute`, it only prepares the qbXML
and queries existing invoices; it creates no ledger and sends no InvoiceAdd.

```powershell
# Use your verified invoice-preview arguments in place of the placeholder below:
python -m salesflo_qb post-invoice <same-source-and-target-arguments> --expected-total 55.35
# Only after reviewing that proposal:
python -m salesflo_qb post-invoice <same-source-and-target-arguments> --expected-total 55.35 --execute
```

The separate SDK application **Salesflo QuickBooks Invoice Importer** needs write
authorization in QuickBooks. The existing inspector keeps its read-only identity.
The importer rechecks the expected open company, preferences and potential duplicate
invoices in the same SDK session immediately before a single InvoiceAdd call. No
ProcessRequest write is automatically retried. Authorization is completed by the user.

The writer supports Serviced bills with existing active Service, Inventory Part or Non-inventory Part
items, a mapped Discount or Non-inventory Part discount item, and an OtherCharge or Non-inventory Part advance-tax item when the invoice
includes advance tax, and QuickBooks sales-tax-disabled
preferences. It preserves the existing item/account setup; it creates no customers,
items or accounts. It uses the verified rounding policy for the recognized report
template, requires the explicitly approved total, and adds no balancing line.
Larger unsupported differences, additional GST/further tax
and Inventory Assembly products are blocked. Product dropdowns include
Service, Inventory Part and Non-inventory Part items, preserving full parent/subitem names and saving
their ListIDs. Inventory invoice lines use the reviewed source quantity, rate and
amount with the selected item's existing QuickBooks setup; no separate inventory
adjustment is created. Unit conversion remains unsupported.

The posting date is the current date in Pakistan (UTC+05:00). QuickBooks assigns
its own invoice number. The complete Salesflo number is preserved in Memo and Other;
the memo also carries the source identity hash (origin, distributor and numeric ID).
No source number is silently truncated to fit the QuickBooks reference field.

`posting.sqlite3` in the per-user AppData folder is the fixed posting ledger;
the global `--db` review-database option does not redirect it. Its OS-held lock
serializes this Windows user's writers. Keep this ledger when moving or backing up
the installation. It stores the source invoice, request/preview snapshot, state,
QuickBooks company-file identity, TxnID and EditSequence. Pending attempts are
committed before starting the writer. A confirmed response is compared with the
expected customer, item IDs, quantities, rates, line amounts, date, memo and total.

Previously imported bills are queried and verified before being skipped. A source
marker can recover a successful write after a lost response or restored ledger.
An uncertain attempt with no verified match requires manual review, never a blind
retry. A matching manual bill (same customer and amount within one paisa) blocks
creation for review even without a source marker. The importer never deletes it.
If QuickBooks creates an unexpected result, its TxnID is retained and the command
reports `imported_needs_review`; that is not permission to create another invoice.

The bridge flushes a write-start event immediately before InvoiceAdd. An
authorization/read-preflight timeout before that event is a known pre-write
failure; a timeout after the event remains uncertain and requires reconciliation.

This command is a single-bill test, not the date-filtered selection/batch interface.
Do not run separate installations against the same company concurrently; the
installation lock cannot serialize another program or another copied installation.

### Local mapping-file workflow

Choose a stable local target-company label. It is a scoping label in phase 1;
it has not been verified against a QuickBooks company file. Use a distinct label
for each target. Future production work must confirm actual company identity.

```text
python -m salesflo_qb mappings export --company MY-COMPANY --file reports/mappings.csv
python -m salesflo_qb mappings import --company MY-COMPANY --file reports/mappings.csv
```

Export creates one row per required customer or item mapping. Fill every `list_id`
with an explicitly verified QuickBooks ListID before importing. No fuzzy matching
or automatic customer/item creation occurs. For item mappings, `unit_conversion`
may hold a positive decimal explicitly supplied by the operator. It does not
resolve unknown unit semantics or enable posting. Do not invent a factor.

Keys include company, origin, distributor label, kind and store/SKU code. The full
normalized distributor label is used because extracting a stable distributor code
has not been verified. Raw labels remain in source cells. A distributor-label
change therefore requires mapping review. Store/SKU codes are exact keys after
whitespace normalization; case is not fuzzy matched.

Mapping imports validate every row before an atomic commit. Blank IDs, duplicate
keys and another company's rows are rejected. Version numbers increase only when
the ListID or conversion changes. Reimporting an unchanged file is idempotent.
Existing mappings are not deleted by omission. Export escaping is reversed on
import to preserve formula-like codes. Imported ListIDs are explicit local mappings,
not proof that a target company contains those IDs.

## Reporting dates

The default report includes all stored invoices and marks its date basis
`unspecified`. Filtering requires an explicit basis:

```text
python -m salesflo_qb preview --company MY-COMPANY --date-basis business --start 2026-11-11 --end 2026-11-11
python -m salesflo_qb preview --company MY-COMPANY --date-basis created --start 2026-11-13
```

Bounds are inclusive, using source calendar dates with no timezone conversion.
Malformed source dates cause filtered reports to fail visibly. A reporting basis
is not an accounting posting-date decision. The sample's apparent business date
and created timestamp are different; both survive collection and storage.

## Optional live read-only fetch

Live HTTP fetching is available through the explicit `fetch` command. The live
`invoice-preview` workflow also uses this client and has retrieved an authenticated
invoice list, detail view and commercial report. Confirm **both grid request
methods**, required headers/cookies and CSRF behavior in authorized DevTools use
before configuring a new account. Do not share session values in chat.

Create a local Git-ignored `config.local.json` with this structure, substituting
confirmed values locally. POST/GET here are examples, not verified observations:

```json
{
  "origin": "https://santex.salesflo.com",
  "list_method": "POST",
  "detail_method": "GET",
  "cookies": {"YOUR_CONFIRMED_COOKIE_NAME": "LOCAL_SESSION_VALUE"},
  "headers": {}
}
```

```text
python -m salesflo_qb fetch --config config.local.json --max-pages 1000 --max-invoices 100000 --rows 100
python -m salesflo_qb runs
```

The client verifies TLS, rejects redirects and login/password forms, redacts
request exceptions, uses 10-second connect/30-second read timeouts, paces requests
sequentially and makes at most three attempts for transient read failures. Session
renewal is user-driven through the browser reconnect button. No challenge bypass,
guessed invoice-ID enumeration or invented date-filter condition is implemented.
Only IDs returned by the list are fetched.

Collection follows reported page count, deduplicates scoped source identities,
detects loops and incorrect page numbers, saves discovered records as it goes,
and refetches the leading page with up to three reconciliation passes. Changes
trigger a new sweep; limits, instability, malformed responses, insufficient unique
records and detail failures produce an incomplete run and exit code 2. Pagination
cannot provide an atomic snapshot of a continuously changing remote account;
incomplete runs must be reviewed and rerun. Preview JSON includes the latest run
and its completion flag; CSV is an invoice-level report, so also inspect `runs`.

## Storage, security and recovery

Default database: `salesflo.sqlite3` in the per-user AppData folder.
Pass `--db PATH` **before** the subcommand to select another database. Original
list/detail bodies and SHA-256 hashes are in `raw_responses`; parsed records and
canonical hashes are in `source_invoices`; numeric strings are never SQLite REALs.
Different raw revisions remain available, without treating fetch timestamps as
canonical invoice content. Schema version 1 is initialized transactionally;
newer unsupported schemas are rejected. Future releases must add migrations.

The database contains customer and business data in plaintext. `data/`, `reports/`,
runtime directories, local config, real captures and database files are ignored
by Git. Use a user-private local folder and Windows access controls; this version
does not provision a Windows DACL or encrypt data. On Unix, newly created data
directories and the database receive owner-only permissions where supported.
Request secrets are not logged, and login responses are not persisted as captures.

An OS-held lock beside the database prevents two app instances from using that
same database. It is released on process exit/crash; the lock file may remain.
Do not delete it to bypass a running instance. No real writer exists yet; production
work must also enforce one writer per verified company across database paths.

Close the app, then back up the SQLite file and any private captures/config to
approved protected storage. Restore a backup to a separate path, point `--db`
there and inspect `runs` and previews. A running collection left by a crash is
marked incomplete when a new collection starts. Retention is manual in phase 1:
raw response revisions and run history are retained until the operator archives
the database. There is no automatic purge. Do not delete import history to force
retries; production retries must reconcile target transactions first.

## Adapter and state behavior

`quickbooks/base.py` defines customer/item reads, queries, adds and reconciliation.
`FakeAdapter` is an in-memory test simulation. `simulate_post` is test-only and
rejects every adapter except the exact fake class. It deliberately bypasses
accounting gates for simulation, uses a `FAKE:` company namespace and never runs
from a user-facing import/sync command. Its `FAKE-TXN-*` results are not real
QuickBooks transactions. No pywin32/COM package is imported or installed.

Allowed lifecycle transitions are defined in `storage.ALLOWED_TRANSITIONS`:

```text
fetched       -> needs_mapping / needs_review / ready / failed
needs_mapping -> needs_review / ready / failed
needs_review  -> needs_mapping / ready / failed
ready         -> needs_mapping / needs_review / posting / failed
posting       -> imported / failed / outcome_unknown
outcome_unknown -> imported / needs_review
failed        -> needs_mapping / needs_review / ready
imported      -> source_changed
source_changed -> needs_review
```

Reports derive `needs_mapping`/`needs_review` from current data; previews do not
claim import success. Fake writes record attempts and only set `imported` with
confirmed fake TxnID/EditSequence. Uncertain or interrupted writes query the fake
target before proceeding. Missing/ambiguous matches require review; no blind retry.
Changes to an imported source become `source_changed`, scoped to its company,
without target updates or deletes. The guarded real single-invoice writer uses the
same lifecycle with a separate fixed ledger and persists the request/preview snapshot.
The fake-only simulation remains isolated from that writer.

## Tests and current limits

```text
python -m pytest -q
```

Tests cover synthetic parsing, four lines among 100 numbered rows, Decimal
precision, idempotent storage, raw/canonical hashes, changes, missing mappings,
company isolation, formula-safe CSV round trips, dates, locks, pagination, moving
lists, retry/redaction/authentication failures, incomplete runs, fake lost-response
and crash reconciliation, and the CLI with network and Windows imports blocked.

The real-capture test is intentionally skipped until the supplied original HTML
is available. Salesflo retrieval, QuickBooks inspection and the guarded posting
preflight have been exercised locally. Tests include known rejection, uncertain
write, lost-response reconciliation, manual duplicates and idempotent reruns.

Verification on 25 November 2026: **100 tests passed, 1 skipped**. The live
`invoice-preview` command also retrieved a real invoice from both Salesflo views,
verified the existing QuickBooks customer/items in the expected company and
calculated the same total as the user's manual entry. It flagged the report's
one-paisa net, per-line tax and promotion-sum differences. No target writes or
local database/mapping writes occurred.

Subsequent posting verification on 25 November 2026: **115 tests passed, 1 skipped**.
After the user removed their manual duplicate and authorized the separate importer,
one real test invoice was created with the approved current-date posting and exact
manual-entry total. Its returned TxnID/EditSequence and request snapshot were saved
in the fixed ledger. An independent readback verified all five lines and source
reference. Rerunning returned `already_imported`, and a further query confirmed
exactly one invoice remained in the test company. The initial authorization-only
timeout was reviewed using the SDK log and a read-only query before proceeding.

Verification on 14 November 2026: **65 tests passed, 1 skipped** on Windows with
Python 3.13.17. The skipped test requires the original Salesflo HTML capture.
The offline `demo`, JSON/CSV `dry-run` and mapping-template export commands also
ran successfully, producing `data/demo.sqlite3`, `reports/demo.json`,
`reports/demo.csv` and `reports/mappings.csv` with synthetic data only.

Broader production posting remains limited by unsupported tax/item variants,
currency/unit/account setup and sale-status/return/revision rules. The desktop
selection interface uses the same guarded writer and blocks unsupported bills.
Browser-based Salesflo reconnect is implemented.
See `Salesflo_QuickBooks_Codex_Spec.md` for the complete business requirements.

## Standalone Windows build

Run `Build standalone.cmd` from the project after installing the `build` and
`browser` extras in the project environment. The single-file output is
`dist\SalesfloQuickBooks.exe`. It bundles Python, Tk, the Playwright driver,
HTTPS certificates and the QuickBooks bridge scripts. No separate browser
download is required; the target computer needs Google Chrome and QuickBooks
Desktop installed. The current build targets Windows x64.

Copy the EXE to the target computer and double-click it. Connect QuickBooks
and sign in using **Connect / Reconnect Salesflo**, then fetch, review and import
selected invoices. Each computer requires its own company connection and setup.
Local sessions, mappings, settings and import history stay in
`%LOCALAPPDATA%\SalesfloQuickBooks`; they are not bundled into the EXE.
Keep this folder when replacing the EXE with a newer version.

This is an unsigned standalone pilot build, not an installer. Validate it on a
second computer with the intended QuickBooks version before wider distribution.
