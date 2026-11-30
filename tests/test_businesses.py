import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from salesflo_qb.businesses import Businesses, salesflo_origin
from salesflo_qb.config import Config
from salesflo_qb.domain import DataError, canonical_json
from salesflo_qb.mappings import export_mappings
from salesflo_qb.storage import Store
from salesflo_qb.sync import preview


def test_profiles_keep_separate_settings_and_browser_sessions(tmp_path):
    businesses = Businesses(tmp_path / 'review.sqlite3', tmp_path / 'configs')
    a = businesses.create('Business A', 'alpha', r'C:\Books\A.qbw')
    b = businesses.create('Business B', 'beta', r'C:\Books\B.qbw')
    assert a['business_id'] != b['business_id']
    assert Config.read(a['config_file']).origin == 'https://alpha.salesflo.com'
    assert Config.read(b['config_file']).origin == 'https://beta.salesflo.com'
    assert json.loads(Path(a['config_file']).read_text())['browser_profile_id'] != json.loads(Path(b['config_file']).read_text())['browser_profile_id']
    businesses.save_connection(a['business_id'], r'C:\Books\A2.qbw', a['config_file'])
    assert businesses.get(b['business_id'])['company_file'] == r'C:\Books\B.qbw'
    with pytest.raises(DataError, match='different business'):
        businesses.save_connection(a['business_id'], r'C:\Books\B.qbw', b['config_file'])
    with pytest.raises(DataError, match='already exists'):
        businesses.create('business a', 'other')


@pytest.mark.parametrize('value', ['', 'https://santex.salesflo.com', 'foo/bar', 'foo.salesflo.com', '-foo', 'foo:443', 'a b'])
def test_subdomain_validation(value):
    with pytest.raises(DataError): salesflo_origin(value)


def test_same_domain_businesses_cannot_share_a_login_profile(tmp_path):
    businesses = Businesses(tmp_path / 'review.sqlite3', tmp_path / 'configs')
    a = businesses.create('A', 'same')
    b = businesses.create('B', 'same')
    with pytest.raises(DataError, match='already used'):
        businesses.save_connection(b['business_id'], '', a['config_file'])


def test_invoice_mappings_history_and_exports_are_business_scoped(tmp_path, invoice):
    database = tmp_path / 'shared.sqlite3'
    with Store(database, business_id='a') as store:
        store.save(invoice, detail_raw='A raw detail')
        with store.db:
            store.save_mapping('QB:same', invoice.source.origin, invoice.source.distributor, 'customer', invoice.source.customer_code, 'QB-A')
        store.transition('QB:same', invoice, 'ready')
        store.transition('QB:same', invoice, 'posting')
        store.transition('QB:same', invoice, 'imported', txn_id='TXN-A', edit_sequence='EDIT-A')
        with store.run(): pass
    with Store(database, business_id='b') as store:
        assert store.get(invoice.source.key) is None
        assert store.invoices() == []
        assert store.mapping('QB:same', invoice, 'customer', invoice.source.customer_code) is None
        assert store.state('QB:same', invoice.source.key) is None
        assert preview(store, 'QB:same')['latest_collection'] is None
        changed = replace(invoice, source=replace(invoice.source, customer_name='Business B customer'))
        store.save(changed, detail_raw='B raw detail')
        with store.db:
            store.save_mapping('QB:same', invoice.source.origin, invoice.source.distributor, 'customer', invoice.source.customer_code, 'QB-B')
        store.transition('QB:same', changed, 'needs_review')
        destination = tmp_path / 'b-mappings.csv'
        export_mappings(store, 'QB:same', destination)
        assert 'QB-B' in destination.read_text(encoding='utf-8-sig')
        assert 'QB-A' not in destination.read_text(encoding='utf-8-sig')
    with Store(database, business_id='a') as store:
        assert store.get(invoice.source.key) == invoice
        assert store.mapping('QB:same', invoice, 'customer', invoice.source.customer_code)['list_id'] == 'QB-A'
        assert store.state('QB:same', invoice.source.key)['state'] == 'imported'
        assert preview(store, 'QB:same')['latest_collection']['status'] == 'complete'
        assert store.db.execute('PRAGMA foreign_key_check').fetchall() == []
        assert store.db.execute('SELECT COUNT(*) FROM source_invoices').fetchone()[0] == 2
        assert store.db.execute('SELECT COUNT(*) FROM raw_responses').fetchone()[0] == 2


def test_version_one_upgrade_preserves_legacy_and_makes_recovery_backup(tmp_path, invoice):
    class VersionOneStore(Store):
        def _business_migration(self): pass
    database = tmp_path / 'v1.sqlite3'
    with VersionOneStore(database) as old, old.db:
        old.db.execute('INSERT INTO source_invoices VALUES (?,?,?,?,?,?,?)',
                       (invoice.source.key, invoice.source.origin, invoice.source.distributor, invoice.source.source_id,
                        canonical_json(invoice.to_dict()), invoice.canonical_hash, 'old-time'))
        old.db.execute('INSERT INTO mappings VALUES (?,?,?,?,?,?,?,?,?)',
                       ('QB:old', invoice.source.origin, invoice.source.distributor, 'customer', invoice.source.customer_code,
                        'OLD-ID', '', 4, 'old-time'))
        old.db.execute('INSERT INTO sync_states VALUES (?,?,?,?,?,?,?,?)',
                       ('QB:old', invoice.source.key, 'imported', invoice.canonical_hash, 'OLD-TXN', 'OLD-EDIT', '{}', 'old-time'))
    with Store(database) as store:
        assert store.get(invoice.source.key) == invoice
        assert store.mapping('QB:old', invoice, 'customer', invoice.source.customer_code)['version'] == 4
        assert store.state('QB:old', invoice.source.key)['txn_id'] == 'OLD-TXN'
        assert store.db.execute('PRAGMA user_version').fetchone()[0] == 2
        assert store.db.execute('PRAGMA foreign_key_check').fetchall() == []
    with sqlite3.connect(str(database) + '.before-businesses.bak') as backup:
        assert backup.execute('PRAGMA user_version').fetchone()[0] == 1
        assert backup.execute('SELECT list_id FROM mappings').fetchone()[0] == 'OLD-ID'
    with Store(database, business_id='new') as store:
        assert store.invoices() == []


def test_existing_settings_are_adopted_once(tmp_path):
    businesses = Businesses(tmp_path / 'review.sqlite3', tmp_path / 'configs')
    config = tmp_path / 'old.json'
    config.write_text(json.dumps({'origin': 'https://santex.salesflo.com', 'list_method': 'POST', 'detail_method': 'GET'}))
    businesses.adopt_legacy({'company_file': r'C:\Existing.qbw', 'config_file': str(config)})
    businesses.adopt_legacy({'company_file': r'C:\Wrong.qbw', 'config_file': str(config)})
    business = businesses.get('legacy')
    assert business['company_file'] == r'C:\Existing.qbw'
    assert business['config_file'] == str(config)
    assert len(businesses.all()) == 1


def test_gui_business_switch_clears_preview_and_restores_settings(tmp_path):
    tk = pytest.importorskip('tkinter')
    from salesflo_qb.gui import App
    try: root = tk.Tk()
    except tk.TclError: pytest.skip('Tk display unavailable')
    root.withdraw()
    try:
        app = App(root, settings_path=tmp_path / 'settings.json')
        a = app.businesses.create('Alpha', 'alpha', r'C:\Books\Alpha.qbw')
        b = app.businesses.create('Beta', 'beta', r'C:\Books\Beta.qbw')
        app.switch_business(business_id=a['business_id'])
        assert app.company_file.get() == a['company_file']
        assert app.config_file.get() == a['config_file']
        app.rows = [object()]
        app.service = object()
        app.fetched_dates = ('old', 'dates')
        app.switch_business(business_id=b['business_id'])
        assert app.rows == [] and app.service is None and app.fetched_dates is None
        assert app.company_file.get() == b['company_file']
        assert app.config_file.get() == b['config_file']
        assert app.business_origin.get() == 'https://beta.salesflo.com'
        assert str(app.import_button['state']) == 'disabled'
        assert app.quickbooks_badge.connection_state == 'unknown'
        assert app.salesflo_badge.connection_state == 'unknown'
        assert json.loads(app.settings_path.read_text())['business_id'] == b['business_id']
        app.switch_business(business_id=a['business_id'])
        assert app.company_file.get() == a['company_file']
        app.busy = True
        app.switch_business(business_id=b['business_id'])
        assert app.business_id == a['business_id']
    finally:
        root.destroy()


def test_cli_business_scope_and_live_config_guard(monkeypatch, capsys):
    from salesflo_qb import migration
    from salesflo_qb.cli import main
    monkeypatch.setattr(migration, 'initialize_data', lambda: None)
    businesses = Businesses()
    a = businesses.create('Alpha', 'alpha')
    b = businesses.create('Beta', 'beta')
    assert main(['--business-id', a['business_id'], 'demo']) == 0
    capsys.readouterr()
    assert main(['--business-id', a['business_id'], 'preview', '--company', 'TEST']) == 0
    assert len(json.loads(capsys.readouterr().out)['invoices']) == 1
    assert main(['--business-id', b['business_id'], 'preview', '--company', 'TEST']) == 0
    assert json.loads(capsys.readouterr().out)['invoices'] == []
    assert main(['--business-id', a['business_id'], 'fetch', '--config', b['config_file']]) == 2
    assert 'subdomain' in capsys.readouterr().err
