"""Writable per-user paths, separate from installed program assets."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys

from .domain import DataError, digest


def data_dir():
    override = os.environ.get('SALESFLO_QB_DATA_DIR')
    if override:
        path = Path(override)
        if not path.is_absolute():
            raise DataError('SALESFLO_QB_DATA_DIR must be an absolute directory')
        return path.resolve()
    if os.name == 'nt':
        base = Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData' / 'Local')
    else:
        base = Path(os.environ.get('XDG_DATA_HOME') or Path.home() / '.local' / 'share')
    return base / 'SalesfloQuickBooks'


def legacy_root():
    return Path(sys.executable).resolve().parent if getattr(sys, 'frozen', False) else Path(__file__).resolve().parents[2]


def profile_id(config_file, origin=None):
    try:
        value = json.loads(Path(config_file).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        value = {}
    if not isinstance(value, dict): value = {}
    identity = value.get('browser_profile_id')
    if identity is not None:
        if not isinstance(identity, str) or not re.fullmatch('[0-9a-f]{24}', identity):
            raise DataError('Invalid saved Salesflo browser-profile identity')
        return identity
    origin = (origin or value.get('origin', 'https://santex.salesflo.com')).rstrip('/')
    return digest(str(Path(config_file).resolve()).casefold() + '|' + origin)[:24]


def default_config(): return data_dir() / 'config.local.json'
def review_db(): return data_dir() / 'review.sqlite3'
def posting_db(): return data_dir() / 'posting.sqlite3'
def settings_file(): return data_dir() / 'desktop-settings.json'
def browser_profiles(): return data_dir() / 'browser-profiles'


def import_config(config_file):
    """Copy an explicitly selected config into managed storage; leave its source intact."""
    import shutil
    from .config import Config
    from .salesflo.session_store import session_path
    source = Path(config_file).resolve()
    root = data_dir().resolve()
    if source.is_relative_to(root): return source
    config = Config.read(source, use_saved_session=False)
    identity = profile_id(source, config.origin)
    destination = root / 'configs' / identity / source.name
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        # An existing managed profile may have a newer reconnect/configuration.
        if profile_id(destination) != identity:
            raise DataError('A different managed configuration already exists at this location')
        return destination
    value = json.loads(source.read_text(encoding='utf-8'))
    value['browser_profile_id'] = identity
    temporary = destination.with_suffix(destination.suffix + '.tmp')
    temporary.write_text(json.dumps(value, indent=2), encoding='utf-8')
    temporary.replace(destination)
    old_session = source.with_name(source.name + '.salesflo-session')
    target_session = session_path(destination)
    if old_session.exists() and not target_session.exists():
        target_session.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(old_session, target_session)
    return destination
