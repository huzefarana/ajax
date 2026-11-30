"""User-driven browser sign-in. Never reads or submits a username/password."""
from __future__ import annotations

from pathlib import Path
import time
from urllib.parse import urlsplit

from ..config import Config
from ..domain import DataError
from .. import paths
from .session_store import save_session, scoped_cookies


def signed_in_location(url, origin):
    candidate, expected = urlsplit(url), urlsplit(origin)
    return (candidate.scheme == expected.scheme and candidate.netloc.lower() == expected.netloc.lower()
            and candidate.path.startswith('/OB/') and not candidate.path.lower().startswith('/ob/login'))


def reconnect(config_file, *, stop=None, progress=lambda message:None, playwright_factory=None,
              saver=save_session, profile_root=None, timeout=600):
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
    saved = False
    try:
        with playwright_factory() as driver:
            try:
                progress('Opening the dedicated Salesflo Chrome window. Sign in there normally; the app does not read your password.')
                context = driver.chromium.launch_persistent_context(str(profile), channel='chrome', headless=False,
                                                                   no_viewport=True, accept_downloads=False)
                context.set_default_timeout(10000)
                page = context.new_page()
                page.goto(config.origin + '/OB/login/', wait_until='domcontentloaded', timeout=30000)
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    if stop and stop.is_set():
                        raise DataError('Salesflo sign-in canceled. The previous saved session was kept.')
                    pages = context.pages
                    if not pages:
                        raise DataError('The sign-in browser was closed. The previous saved session was kept.')
                    if any(signed_in_location(p.url, config.origin) for p in pages):
                        progress('Saving Salesflo browser session…')
                        cookies = scoped_cookies(context.cookies(
                            [config.origin + '/OB/grid/', config.origin + '/OB/invoice_reports/']), config.origin)
                        if stop and stop.is_set():
                            raise DataError('Salesflo sign-in canceled. The previous saved session was kept.')
                        saver(config_file, config.origin, cookies)
                        saved = True
                        return {'origin': config.origin, 'distributors': []}
                    pages[0].wait_for_timeout(300)
                raise DataError('Salesflo sign-in timed out. Try Reconnect again; the previous saved session was kept.')
            finally:
                if context is not None:
                    try: context.close()
                    except Exception: pass  # Never hide a successfully saved session.
    except DataError:
        raise
    except Exception:
        if saved:
            return {'origin': config.origin, 'distributors': []}
        raise DataError('The Salesflo browser connection stopped. Ensure Chrome is installed, close another app sign-in window, then try Reconnect again.') from None
