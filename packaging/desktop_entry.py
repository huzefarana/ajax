"""Standalone GUI entry point; --self-test checks the frozen runtime in isolation."""
from __future__ import annotations

import argparse
import json
import multiprocessing
import os
from pathlib import Path
import sys
import uuid


def self_test(output, browser=False):
    """No Salesflo/QuickBooks requests or writes; use an explicit isolated data root."""
    import tkinter as tk
    from salesflo_qb import paths
    from salesflo_qb.gui import App
    from salesflo_qb.migration import initialize_data
    from salesflo_qb.quickbooks import inspect
    from salesflo_qb.salesflo.session_store import protect, unprotect
    if not os.environ.get('SALESFLO_QB_DATA_DIR'):
        raise RuntimeError('Self-test requires an explicit isolated SALESFLO_QB_DATA_DIR')
    report = {'frozen': bool(getattr(sys, 'frozen', False)), 'python': sys.version.split()[0],
              'data_dir': str(paths.data_dir()), 'checks': {}}
    initialize_data(source_root=paths.data_dir().parent / ('empty-self-test-source-' + uuid.uuid4().hex))
    scripts = Path(inspect.__file__).parent
    for name in ('inspect.ps1', 'post.ps1'):
        if not (scripts / name).is_file(): raise RuntimeError('Missing bundled QuickBooks script: ' + name)
    report['checks']['quickbooks_scripts'] = True
    import certifi
    if not Path(certifi.where()).is_file(): raise RuntimeError('Missing HTTPS certificate bundle')
    report['checks']['https_certificates'] = True
    sample = b'SYNTHETIC_PACKAGING_TEST_ONLY'
    if unprotect(protect(sample)) != sample: raise RuntimeError('Windows session protection failed')
    report['checks']['windows_session_protection'] = True
    root = tk.Tk()
    root.withdraw()
    try:
        app = App(root)
        root.update_idletasks()
        if app.settings_path != paths.settings_file(): raise RuntimeError('Wrong settings path')
        report['checks']['desktop_widgets'] = True
    finally:
        root.destroy()
    from playwright.sync_api import sync_playwright
    with sync_playwright() as driver:
        report['checks']['playwright_driver'] = driver.chromium.name == 'chromium'
        if browser:
            context = driver.chromium.launch_persistent_context(str(paths.data_dir() / 'browser-smoke'),
                                                               channel='chrome', headless=False,
                                                               no_viewport=True, accept_downloads=False)
            try:
                page = context.new_page()
                page.goto('about:blank', wait_until='domcontentloaded', timeout=15000)
                if page.url != 'about:blank': raise RuntimeError('Unexpected browser location')
                report['checks']['chrome_launch'] = True
            finally:
                context.close()
    report['passed'] = all(report['checks'].values())
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2), encoding='utf-8')


def main():
    multiprocessing.freeze_support()
    parser = argparse.ArgumentParser(description='Salesflo QuickBooks desktop app')
    parser.add_argument('--self-test', action='store_true', help='Run isolated packaged-runtime checks')
    parser.add_argument('--check-browser', action='store_true', help='Include a blank Chrome window in the self-test')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if args.self_test:
        if args.output is None: parser.error('--self-test requires --output')
        try:
            self_test(args.output, args.check_browser)
        except Exception as error:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps({'passed':False, 'error_type':type(error).__name__, 'error':str(error)}, indent=2), encoding='utf-8')
            return 1
        return 0
    from salesflo_qb.gui import main as open_gui
    open_gui()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
