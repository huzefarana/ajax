from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from .config import Config
from .domain import DataError, Invoice
from .mappings import export_mappings, import_mappings
from .salesflo.client import Client, collect
from .salesflo.parsers import parse_details, parse_list
from .storage import Store
from .sync import export_report, preview


def parser():
    root = argparse.ArgumentParser(description="Salesflo invoice review and guarded QuickBooks imports")
    root.add_argument("--db", type=Path, default=None, help="Explicit review database; otherwise the per-user AppData database")
    root.add_argument('--business-id', default='legacy', help='Saved business identity; defaults to the existing legacy business')
    commands = root.add_subparsers(dest="command", required=True)
    demo = commands.add_parser("demo", help="Load clearly synthetic offline fixtures")
    demo.add_argument("--fixtures", type=Path, default=Path(__file__).resolve().parent / "fixtures")
    load = commands.add_parser("load", help="Load local captures; never accesses the network")
    load.add_argument("--list", type=Path, required=True)
    load.add_argument("--details-dir", type=Path, required=True, help="Contains <source-id>.html files")
    load.add_argument("--origin", default="https://santex.salesflo.com")
    fetch = commands.add_parser("fetch", help="Explicit live read-only collection with locally configured session")
    fetch.add_argument("--config", type=Path, required=True)
    fetch.add_argument("--max-pages", type=int, default=1000)
    fetch.add_argument("--max-invoices", type=int, default=100000)
    fetch.add_argument("--rows", type=int, default=100)
    for command in ("preview", "dry-run"):
        report = commands.add_parser(command)
        report.add_argument("--company", required=True, help="Explicit stable target company identity; a local label until verified")
        report.add_argument("--date-basis", choices=("settlement", "unspecified", "business", "created"), default="settlement")
        report.add_argument("--start")
        report.add_argument("--end")
        if command == "dry-run":
            report.add_argument("--output", type=Path, required=True)
            report.add_argument("--format", choices=("json", "csv"), default="json")
    mappings = commands.add_parser("mappings")
    actions = mappings.add_subparsers(dest="action", required=True)
    for action in ("import", "export"):
        cmd = actions.add_parser(action)
        cmd.add_argument("--company", required=True)
        cmd.add_argument("--file", type=Path, required=True)
    commands.add_parser("runs", help="Inspect collection completion status")
    inspect = commands.add_parser("qb-inspect", help="Read the open QuickBooks company, customers and items; no writes")
    inspect.add_argument("--customer", action="append", help="Exact QuickBooks full name; repeat to check several")
    inspect.add_argument("--item", action="append", help="Exact QuickBooks full name; repeat to check several")
    live = commands.add_parser("invoice-preview", help="Fetch one Salesflo bill and verify QuickBooks names; never posts")
    live.add_argument("--config", type=Path, required=True)
    live.add_argument("--invoice-number", required=True)
    live.add_argument("--company-file", required=True, help="Expected absolute path of the open QuickBooks company")
    live.add_argument("--customer", required=True, help="Explicit exact QuickBooks customer full name")
    live.add_argument("--item", action="append", required=True, help="SKU=Exact QuickBooks FullName; repeat for each SKU")
    live.add_argument("--discount-item", required=True)
    live.add_argument("--advance-tax-item", help="Required when the source invoice includes advance tax")
    live.add_argument("--max-pages", type=int, default=10)
    live.add_argument("--rows", type=int, default=100)
    post = commands.add_parser("post-invoice", parents=[live], add_help=False,
                               help="Prepare/check one invoice; --execute makes one guarded QuickBooks write")
    post.add_argument("--expected-total", required=True, help="Explicitly approved total, for example 31947.37")
    post.add_argument("--execute", action="store_true", help="Create once after duplicate checks; requires separate SDK write authorization")
    commands.add_parser("gui", help="Review and import invoices by loadform settlement date")
    migrate = commands.add_parser('migrate-data', help='Back up, verify and copy legacy saved data to per-user AppData')
    migrate.add_argument('--from', dest='source_root', type=Path, help='Legacy project/installation folder')
    return root


def load_local(store, list_path, details_dir, origin):
    raw = list_path.read_text(encoding="utf-8-sig")
    page = parse_list(raw, origin)
    failures = 0
    with store.run():
        for source in page.invoices:
            store.discover(source, raw)
            path = details_dir / (source.source_id + ".html")
            try:
                detail_raw = path.read_text(encoding="utf-8-sig")
                try:
                    details = parse_details(detail_raw)
                except DataError:
                    store.save(Invoice(source, None), detail_raw=detail_raw)
                    raise
                store.save(Invoice(source, details), detail_raw=detail_raw)
            except (DataError, OSError):
                store.save(Invoice(source, None))
                failures += 1
        if failures:
            raise DataError(f"Local load incomplete: {failures} detail files missing/invalid; discovered records retained")
        if page.total > 1 or page.records != len(page.invoices):
            raise DataError("Loaded one captured page only; collection is incomplete according to pagination metadata")
    return len(page.invoices)


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.command == 'migrate-data':
            from .migration import initialize_data
            print(json.dumps(initialize_data(source_root=args.source_root), indent=2))
            return 0
        if args.command == "gui":
            from .gui import main as open_gui
            open_gui()
            return 0
        if args.business_id != 'legacy':
            from .migration import initialize_data
            from .businesses import Businesses
            from .posting import company_key
            initialize_data()
            business = Businesses().get(args.business_id)
            if hasattr(args, 'config') and Config.read(args.config, use_saved_session=False).origin != business['origin']:
                raise DataError('The Salesflo configuration differs from the selected business subdomain.')
            if hasattr(args, 'company_file') and (not business['company_file'] or
                    company_key(args.company_file) != company_key(business['company_file'])):
                raise DataError('The QuickBooks company differs from the selected business.')
        if args.command in ("invoice-preview", "post-invoice"):
            import ntpath
            from .invoice_preview import live_preview, parse_item_names
            from .quickbooks.inspect import inspect_quickbooks
            if not ntpath.isabs(args.company_file) or not ntpath.splitdrive(args.company_file)[0]:
                raise DataError("--company-file must be an absolute Windows path")
            item_names = parse_item_names(args.item)
            inspector = inspect_quickbooks
            if args.command == "post-invoice":
                from .migration import initialize_data
                initialize_data()
                inspector = lambda customers, items: inspect_quickbooks(
                    customers, items, include_invoices=True, include_preferences=True)
            client = Client(Config.read(args.config))
            try:
                report = live_preview(client, args.invoice_number, inspector=inspector,
                                      company_file=args.company_file, customer_name=args.customer,
                                      item_names=item_names, discount_name=args.discount_item,
                                      advance_tax_name=args.advance_tax_item, max_pages=args.max_pages, rows=args.rows)
            finally:
                client.close()
            if args.command == "post-invoice":
                from .posting import candidates, post_once, prepare_post
                packet = prepare_post(report, args.expected_total)
                if not args.execute:
                    matches = candidates(report, report['existing_invoices'])
                    print(json.dumps({'result': 'duplicate_review_required' if matches else 'ready_for_single_test',
                                      'imported': False, 'invoice_number': report['invoice_number'],
                                      'expected_total': packet['expected_total'], 'posting_date': packet['posting_date'],
                                      'company_file': report['company_file'], 'existing_candidates': matches,
                                      'invoice_add_xml': packet['invoice_add'],
                                      'review_issues': [i for i in report['issues'] if i['code'] not in
                                                        ('posting_unavailable', 'duplicate_check_not_performed', 'posting_date_review')]}, indent=2))
                    return 2 if matches else 0
                # One fixed ledger per Windows user is shared across program updates.
                from .migration import initialize_data
                from .paths import posting_db
                initialize_data()
                ledger = posting_db()
                with Store(ledger, business_id=args.business_id) as store:
                    result = post_once(report, packet, store)
                print(json.dumps(result, indent=2))
                return 0 if result['result'] != 'imported_needs_review' else 2
            print(json.dumps(report, indent=2, ensure_ascii=False))
            return 0  # A complete preview is successful even when posting remains blocked.
        if args.command == "qb-inspect":
            from .quickbooks.inspect import inspect_quickbooks
            report = inspect_quickbooks(args.customer, args.item)
            print(json.dumps(report, indent=2, ensure_ascii=False))
            return 2 if report["missing_customers"] or report["missing_items"] else 0
        if hasattr(args, "company") and not args.company.strip():
            raise DataError("Company identity cannot be blank")
        # Check the selected configuration before migration, then reload it with
        # the migrated protected session once AppData has been initialized.
        if args.command == 'fetch': Config.read(args.config, use_saved_session=False)
        if args.db is None:
            from .migration import initialize_data
            from .paths import data_dir
            initialize_data()
            args.db = data_dir() / ('review.sqlite3' if args.business_id != 'legacy' else 'salesflo.sqlite3')
        config = Config.read(args.config) if args.command == "fetch" else None
        with Store(args.db, business_id=args.business_id) as store:
            if args.command == "demo":
                count = load_local(store, args.fixtures / "synthetic_list.json", args.fixtures, "https://synthetic.invalid")
                print(f"Loaded {count} SYNTHETIC invoices. NOT IMPORTED. No network or QuickBooks access.")
            elif args.command == "load":
                count = load_local(store, args.list, args.details_dir, args.origin.rstrip("/"))
                print(f"Loaded {count} captured invoices. NOT IMPORTED.")
            elif args.command == "fetch":
                client = Client(config)
                try:
                    result = collect(client, store, max_pages=args.max_pages, max_invoices=args.max_invoices,
                                     rows=args.rows, settlements=client.settlement_dates())
                finally:
                    client.close()
                print(f"Collected {result.discovered} invoices. NOT IMPORTED.")
            elif args.command in ("preview", "dry-run"):
                report = preview(store, args.company, date_basis=args.date_basis, start=args.start, end=args.end)
                if args.command == "preview":
                    print(json.dumps(report, indent=2, ensure_ascii=False))
                else:
                    store.check_output_path(args.output)
                    export_report(report, args.output, args.format)
                    print(f"NOT IMPORTED: {len(report['invoices'])} invoices reported to {args.output}")
            elif args.command == "mappings":
                operation = import_mappings if args.action == "import" else export_mappings
                print(f"{operation(store, args.company, args.file)} mappings {args.action}ed. No QuickBooks changes.")
            elif args.command == "runs":
                print(json.dumps([dict(r) for r in store.db.execute("SELECT * FROM sync_runs WHERE business_id=? ORDER BY id DESC", (store.business_id,))], indent=2))
        return 0
    except (DataError, OSError, sqlite3.Error):
        # Never print a requests exception, response body or config contents.
        # DataError messages are controlled by this application and contain no sessions.
        error = sys.exc_info()[1]
        message = str(error) if isinstance(error, DataError) else "Local file/database operation failed; verify paths and permissions"
        print("Error: " + message, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
