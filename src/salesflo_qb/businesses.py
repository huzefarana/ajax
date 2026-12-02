"""Business profiles in the shared review database; no QuickBooks writes."""
from __future__ import annotations

import json
from pathlib import Path
import re
import uuid

from . import paths
from .config import Config
from .domain import DataError
from .storage import Store, now


def salesflo_origin(subdomain):
    subdomain = subdomain.strip().lower()
    if not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', subdomain):
        raise DataError('Enter only the Salesflo subdomain, for example santex.')
    return 'https://' + subdomain + '.salesflo.com'


class Businesses:
    def __init__(self, database=None, config_root=None):
        self.database = Path(database) if database is not None else paths.review_db()
        self.config_root = Path(config_root) if config_root is not None else paths.data_dir() / 'businesses'

    def all(self):
        with Store(self.database) as store:
            return [dict(row) for row in store.db.execute('SELECT * FROM businesses ORDER BY name COLLATE NOCASE')]

    def get(self, business_id):
        with Store(self.database) as store:
            row = store.db.execute('SELECT * FROM businesses WHERE business_id=?', (business_id,)).fetchone()
        if row is None:
            raise DataError('Select a saved business first.')
        return dict(row)

    def adopt_legacy(self, settings):
        """Attach existing settings/data to the reserved legacy identity, without relabelling records."""
        if self.all(): return
        config_file = Path(settings.get('config_file') or paths.default_config())
        if not config_file.is_file(): return
        config = Config.read(config_file, use_saved_session=False)
        with Store(self.database) as store, store.db:
            store.db.execute('''INSERT OR IGNORE INTO businesses VALUES (?,?,?,?,?,?,?)''',
                             ('legacy', 'Existing business', config.origin, settings.get('company_file', ''),
                              str(config_file), now(), now()))

    def create(self, name, subdomain, company_file='', distribution_margin_percent='0'):
        from .quickbooks.catalog import margin_value
        margin = str(margin_value(distribution_margin_percent))
        name = name.strip()
        if not name: raise DataError('Enter a business name.')
        origin = salesflo_origin(subdomain)
        identity = uuid.uuid4().hex
        config_file = self.config_root / identity / 'config.local.json'
        with Store(self.database) as store:
            if store.db.execute('SELECT 1 FROM businesses WHERE name=? COLLATE NOCASE', (name,)).fetchone():
                raise DataError('A business with this name already exists.')
            config_file.parent.mkdir(parents=True, exist_ok=True)
            config_file.write_text(json.dumps({'origin': origin, 'list_method': 'POST', 'detail_method': 'GET',
                                              'cookies': {}, 'headers': {}, 'distribution_margin_percent': margin,
                                              'browser_profile_id': uuid.uuid4().hex[:24]}, indent=2), encoding='utf-8')
            with store.db:
                store.db.execute('INSERT INTO businesses VALUES (?,?,?,?,?,?,?)',
                                 (identity, name, origin, company_file.strip(), str(config_file), now(), now()))
        return self.get(identity)

    def save_connection(self, business_id, company_file, config_file):
        business = self.get(business_id)
        if Config.read(Path(config_file), use_saved_session=False).origin != business['origin']:
            raise DataError('This Salesflo session file belongs to a different business subdomain.')
        with Store(self.database) as store, store.db:
            profile = paths.profile_id(config_file)
            for other in store.db.execute('SELECT * FROM businesses WHERE business_id<>?', (business_id,)):
                if paths.profile_id(other['config_file']) == profile:
                    raise DataError('This session file is already used by another business. Use this business\'s own session file.')
            store.db.execute('UPDATE businesses SET company_file=?,config_file=?,updated_at=? WHERE business_id=?',
                             (company_file.strip(), str(config_file), now(), business_id))
