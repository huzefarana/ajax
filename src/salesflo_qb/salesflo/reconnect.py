"""User-driven browser sign-in. Never reads or submits a username/password."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import time
from urllib.parse import urlsplit

from ..config import Config
from ..domain import DataError
from .. import paths
from .client import Client
from .parsers import SessionExpired, parse_list
from .session_store import save_session, scoped_cookies

def verify_cookies(config, cookies):
    """Only the browser's scoped cookies may authenticate this check."""
    clean = scoped_cookies(cookies, config.origin)
    config = replace(config, cookies={}, browser_cookies=clean,
                     headers={k:v for k,v in config.headers.items() if k.casefold() not in ('cookie','authorization')})
    client = Client(config)
    try:
        page = parse_list(client.list(1, 1), config.origin)
        # Retain any cookie rotation performed by the verification request.
        refreshed = [{'name': c.name, 'value': c.value, 'domain': c.domain, 'path': c.path,
                      'secure': c.secure, 'expires': c.expires if c.expires is not None else -1,
                      'httpOnly': c.has_nonstandard_attr('HttpOnly') and c.get_nonstandard_attr('HttpOnly') is not False}
                     for c in client.session.cookies]
        return {'cookies': scoped_cookies(refreshed, config.origin),
                'distributors': sorted({s.distributor for s in page.invoices})}
    finally:
        client.close()


def signed_in_location(url, origin):
    candidate, expected = urlsplit(url), urlsplit(origin)
    return (candidate.scheme == expected.scheme and candidate.netloc.lower() == expected.netloc.lower()
            and candidate.path.startswith('/OB/') and not candidate.path.lower().startswith('/ob/login'))


def reconnect(config_file, *, stop=None, progress=lambda message:None, playwright_factory=None,
              verifier=verify_cookies, saver=save_session, profile_root=None, timeout=600):
    config_file = Path(config_file)
    config = Config.read(config_file, use_saved_session=False)
    if playwright_factory is None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            raise DataError('The browser sign-in component is not installed. Ask your setup administrator to install the browser extra.') from None
        playwright_factory = sync_playwright
    profile = Path(profile_root or paths.browser_profiles()) / paths.profile_id(config_file, config.origin)
    profile.mkdir(parents=True, exist_ok=True)
    context = None
    validated = False
    try:
        with playwright_factory() as driver:
            try:
                progress('Opening the dedicated Salesflo Chrome window. Sign in there normally; the app does not read your password.')
                context = driver.chromium.launch_persistent_context(str(profile), channel='chrome', headless=False,
                                                                   no_viewport=True, accept_downloads=False)
                context.set_default_timeout(10000)
                page = context.new_page()
                page.goto(config.origin + '/OB/login/', wait_until='domcontentloaded', timeout=30000)
                deadline, next_check = time.monotonic() + timeout, 0
                while time.monotonic() < deadline:
                    if stop and stop.is_set():
                        raise DataError('Salesflo sign-in canceled. The previous saved session was kept.')
                    pages = context.pages
                    if not pages:
                        raise DataError('The sign-in browser was closed. The previous saved session was kept.')
                    if time.monotonic() >= next_check and any(signed_in_location(p.url, config.origin) for p in pages):
                        progress('Checking Salesflo invoice access…')
                        cookies = context.cookies([config.origin + '/OB/grid/', config.origin + '/OB/invoice_reports/'])
                        try:
                            result = verifier(config, cookies)
                        except SessionExpired:
                            progress('Sign-in is not complete yet. Finish signing in in the Salesflo browser window.')
                            next_check = time.monotonic() + 5
                        else:
                            if stop and stop.is_set():
                                raise DataError('Salesflo sign-in canceled. The previous saved session was kept.')
                            saver(config_file, config.origin, result['cookies'])
                            validated = True
                            return {'origin': config.origin, 'distributors': result['distributors']}
                    pages[0].wait_for_timeout(300)
                raise DataError('Salesflo sign-in timed out. Try Reconnect again; the previous saved session was kept.')
            finally:
                if context is not None:
                    try: context.close()
                    except Exception: pass  # Never hide a successfully saved, verified session.
    except DataError:
        raise
    except Exception:
        if validated:
            return {'origin': config.origin, 'distributors': result['distributors']}
        raise DataError('The Salesflo browser connection stopped. Ensure Chrome is installed, close another app sign-in window, then try Reconnect again.') from None
