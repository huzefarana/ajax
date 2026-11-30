import json
from pathlib import Path
import sqlite3

import pytest

from salesflo_qb import migration, paths
from salesflo_qb.config import Config
from salesflo_qb.domain import DataError
from salesflo_qb.salesflo.session_store import session_path
from salesflo_qb.storage import Store


@pytest.fixture
def legacy(tmp_path, invoice):
    root=tmp_path/'legacy'
    data=root/'data'
    data.mkdir(parents=True)
    config=root/'config.local.json'
    config.write_text(json.dumps({'origin':'https://synthetic.invalid','list_method':'POST','detail_method':'GET',
                                  'cookies':{'session':'SYNTHETIC_ONLY_SECRET'},'headers':{}}))
    identity=paths.profile_id(config)
    config.with_name(config.name+'.salesflo-session').write_bytes(b'SYNTHETIC_ENCRYPTED_EXPORT')
    profile=data/'browser-profiles'/identity/'Default'
    profile.mkdir(parents=True)
    (profile/'Cookies').write_bytes(b'SYNTHETIC_BROWSER_DATA')
    (data/'desktop-settings.json').write_text(json.dumps({'company_file':r'C:\Test\ABC.qbw','config_file':str(config)}))
    with Store(data/'review.sqlite3') as store:
        store.save(invoice)
        with store.db:
            store.db.execute('INSERT INTO mappings (company,origin,distributor,kind,source_code,list_id,unit_conversion,version,updated_at) VALUES (?,?,?,?,?,?,?,?,?)',
                             ('QB:test',invoice.source.origin,invoice.source.distributor,'customer',invoice.source.customer_code,
                              'FAKE-CUSTOMER-ID','',1,'2026-11-25'))
    with Store(data/'posting.sqlite3') as store:
        store.save(invoice)
        store.transition('QB:test',invoice,'ready')
        store.transition('QB:test',invoice,'posting',mapping_versions={'snapshot':'SYNTHETIC'})
        store.transition('QB:test',invoice,'imported',txn_id='FAKE-QB-TXN',edit_sequence='EDIT-1',mapping_versions={'snapshot':'SYNTHETIC'})
    return root,identity


def migrate(root):
    return migration.initialize_data(source_root=root,idle_check=lambda root:None)


def test_migration_preserves_databases_config_sessions_and_profile_identity(legacy):
    root,identity=legacy
    original={p.name:migration.file_hash(p) for p in (root/'data').glob('*.sqlite3')}
    config_before=(root/'config.local.json').read_bytes()
    result=migrate(root)
    target=paths.data_dir()
    assert result['status']=='migrated'
    assert {p.name:migration.file_hash(p) for p in (root/'data').glob('*.sqlite3')}==original
    assert (root/'config.local.json').read_bytes()==config_before
    with sqlite3.connect(target/'posting.sqlite3') as db:
        assert db.execute('SELECT txn_id,edit_sequence,state FROM sync_states').fetchall()==[('FAKE-QB-TXN','EDIT-1','imported')]
    with sqlite3.connect(target/'review.sqlite3') as db:
        assert db.execute('SELECT list_id,version FROM mappings').fetchall()==[('FAKE-CUSTOMER-ID',1)]
    new_config=target/'config.local.json'
    assert paths.profile_id(new_config)==identity==paths.profile_id(root/'config.local.json')
    assert Config.read(new_config,use_saved_session=False).origin=='https://synthetic.invalid'
    assert session_path(new_config).read_bytes()==b'SYNTHETIC_ENCRYPTED_EXPORT'
    assert session_path(root/'config.local.json')==session_path(new_config)
    assert (target/'browser-profiles'/identity/'Default'/'Cookies').read_bytes()==b'SYNTHETIC_BROWSER_DATA'
    settings=json.loads((target/'desktop-settings.json').read_text())
    assert settings=={'company_file':r'C:\Test\ABC.qbw','config_file':str(new_config)}
    backup=Path(result['backup'])
    assert (backup/'configurations'/'0'/'config.local.json').read_bytes()==config_before
    assert (backup/'data'/'posting.sqlite3').is_file()


def test_migration_never_overwrites_newer_runtime_data(legacy):
    root,_=legacy
    initial=migrate(root)
    active=paths.default_config()
    active.write_text(json.dumps({'new_runtime_value':True}))
    assert migrate(root)['status']=='already_initialized'
    assert json.loads(active.read_text())=={'new_runtime_value':True}
    assert migrate(root)['created_at']==initial['created_at']


def test_unknown_existing_destination_is_not_overwritten(legacy):
    root,_=legacy
    target=paths.data_dir(); target.mkdir()
    existing=target/'posting.sqlite3'; existing.write_bytes(b'DO_NOT_OVERWRITE')
    with pytest.raises(DataError,match='nothing was overwritten'): migrate(root)
    assert existing.read_bytes()==b'DO_NOT_OVERWRITE'


def test_incomplete_copy_is_never_activated(legacy,monkeypatch):
    root,_=legacy
    def fail(*args,**kwargs): raise DataError('Synthetic interrupted backup')
    monkeypatch.setattr(migration,'snapshot_database',fail)
    with pytest.raises(DataError,match='interrupted'): migrate(root)
    assert not paths.data_dir().exists()
    assert (root/'data'/'posting.sqlite3').is_file()
    assert list(paths.data_dir().parent.glob('.app-data-migration-*'))


def test_open_source_database_blocks_migration(legacy):
    root,_=legacy
    with Store(root/'data'/'posting.sqlite3'):
        with pytest.raises(DataError,match='Another app operation'): migrate(root)
    assert not paths.data_dir().exists()


def test_sqlite_backup_includes_uncheckpointed_wal(tmp_path):
    source=tmp_path/'wal.sqlite3'
    with sqlite3.connect(source) as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('CREATE TABLE important (value TEXT)')
        db.execute("INSERT INTO important VALUES ('FAKE-TXN-IN-WAL')")
        db.commit()
        assert Path(str(source)+'-wal').exists()
        target=tmp_path/'copy.sqlite3'
        summary=migration.snapshot_database(source,target)
        assert summary['rows']['important']==1
        with sqlite3.connect(target) as copied:
            assert copied.execute('SELECT value FROM important').fetchone()[0]=='FAKE-TXN-IN-WAL'


def test_fresh_install_initializes_private_defaults_without_legacy_data(tmp_path):
    result=migrate(tmp_path/'nonexistent-legacy')
    assert result['status']=='initialized' and result['databases']=={}
    assert Config.read(paths.default_config()).cookies=={}
    assert not paths.posting_db().exists()


def test_missing_migrated_import_history_blocks_reinitialization(legacy):
    root,_=legacy
    migrate(root)
    paths.posting_db().unlink()
    with pytest.raises(DataError,match='missing'): migrate(root)
    assert not paths.posting_db().exists()


def test_nested_destination_is_rejected(legacy):
    root,_=legacy
    with pytest.raises(DataError,match='separate'): migration.initialize_data(source_root=root,target=root/'data'/'new')


def test_importing_config_uses_managed_copy_and_preserves_stable_identity(tmp_path):
    migrate(tmp_path/'empty')
    external=tmp_path/'operator-config.json'
    external.write_text(json.dumps({'origin':'https://synthetic.invalid','list_method':'POST','detail_method':'GET','cookies':{},'headers':{}}))
    original=external.read_bytes()
    expected=paths.profile_id(external)
    managed=paths.import_config(external)
    assert managed.is_relative_to(paths.data_dir())
    assert paths.profile_id(managed)==expected
    assert paths.import_config(external)==managed
    assert external.read_bytes()==original


def test_real_default_location_is_per_user_localappdata(tmp_path,monkeypatch):
    monkeypatch.delenv('SALESFLO_QB_DATA_DIR')
    monkeypatch.setenv('LOCALAPPDATA',str(tmp_path/'Local'))
    if __import__('os').name=='nt': assert paths.data_dir()==tmp_path/'Local'/'SalesfloQuickBooks'


def test_saved_external_configuration_is_copied_and_relinked(legacy,tmp_path):
    root,_=legacy
    external=tmp_path/'external'/'account.json'
    external.parent.mkdir()
    external.write_text(json.dumps({'origin':'https://synthetic.invalid','list_method':'POST','detail_method':'GET','cookies':{},'headers':{}}))
    old_settings=root/'data'/'desktop-settings.json'
    settings=json.loads(old_settings.read_text())
    settings['config_file']=str(external)
    old_settings.write_text(json.dumps(settings))
    expected=paths.profile_id(external)
    migrate(root)
    settings=json.loads(paths.settings_file().read_text())
    configured=Path(settings['config_file'])
    assert configured.is_relative_to(paths.data_dir()/'configs')
    assert paths.profile_id(configured)==expected
    assert external.is_file()


def test_malformed_migration_marker_is_reported_without_overwriting(tmp_path):
    paths.data_dir().mkdir()
    marker=paths.data_dir()/migration.MARKER
    marker.write_text('[]')
    with pytest.raises(DataError,match='Unsupported'):
        migrate(tmp_path/'empty')
    assert marker.read_text()=='[]'
