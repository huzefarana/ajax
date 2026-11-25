"""One-time verified copy to AppData. Never deletes or rewrites legacy data."""
from __future__ import annotations

from contextlib import ExitStack, closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import uuid

from .domain import DataError
from . import paths

MARKER = 'runtime-data.json'


class FileLock:
    def __init__(self, path, *, create=True):
        self.path, self.create = Path(path), create
    def __enter__(self):
        self.file = self.path.open('a+b' if self.create else 'r+b')
        try:
            if self.create and self.file.seek(0, 2) == 0:
                self.file.write(b'0'); self.file.flush()
            self.file.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.file.close()
            raise DataError('Another app operation is using saved data. Close the app and Salesflo browser, then retry migration.') from None
        return self
    def __exit__(self, *args): self.file.close()


def check_legacy_idle(root):
    if os.name != 'nt': return
    shell = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    script = r'''
$ErrorActionPreference='Stop'
$info=[Console]::In.ReadToEnd() | ConvertFrom-Json
$running=Get-CimInstance Win32_Process | Where-Object {
    $_.ProcessId -notin @($info.pid,$info.parent) -and (
      ($_.Name -in @('python.exe','pythonw.exe') -and $_.CommandLine -match 'salesflo_qb\s+gui') -or
      ($_.Name -eq 'chrome.exe' -and $_.CommandLine -and
       $_.CommandLine.IndexOf($info.profiles,[StringComparison]::OrdinalIgnoreCase) -ge 0))
}
if ($running) { exit 3 }
'''
    try:
        result = subprocess.run([str(shell), '-NoProfile', '-NonInteractive', '-Command', script],
                                input=json.dumps({'pid':os.getpid(),'parent':os.getppid(),
                                                  'profiles':str(Path(root) / 'data' / 'browser-profiles')}),
                                capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        raise DataError('Could not verify that the old app/browser is closed; migration was not started') from None
    if result.returncode:
        raise DataError('Close all Invoice Import windows and their dedicated Salesflo browser before migrating. No saved data was replaced.')


def file_hash(path):
    result = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''): result.update(block)
    return result.hexdigest()


def database_summary(connection):
    tables = [r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    counts = {name: connection.execute('SELECT COUNT(*) FROM "' + name.replace('"','""') + '"').fetchone()[0] for name in tables}
    checksum = hashlib.sha256()
    for statement in connection.iterdump(): checksum.update(statement.encode('utf-8')); checksum.update(b'\n')
    return {'rows': counts, 'logical_sha256': checksum.hexdigest()}


def snapshot_database(source, destination):
    with closing(sqlite3.connect(Path(source).resolve().as_uri() + '?mode=ro', uri=True)) as original:
        with closing(sqlite3.connect(destination)) as copied:
            original.backup(copied)
            if copied.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise DataError('A copied database failed verification; the old data remains active')
            summary = database_summary(copied)
            if summary != database_summary(original):
                raise DataError('Database contents changed during migration; close the old app and retry')
            return summary


def copy_verified(source, destination):
    source, destination = Path(source), Path(destination)
    if source.is_symlink() or (hasattr(source, 'is_junction') and source.is_junction()):
        raise DataError('A saved-data folder contains a linked path; review it before migration')
    if source.is_dir():
        destination.mkdir(parents=True, exist_ok=True)
        for child in source.iterdir():
            if child.name.startswith('Singleton') or child.name in ('lockfile',): continue
            copy_verified(child, destination / child.name)
    else:
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        if file_hash(source) != file_hash(destination):
            raise DataError('A saved file changed during migration; no new data location was activated')


def initialize_data(*, source_root=None, target=None, idle_check=check_legacy_idle):
    source_root = Path(source_root or paths.legacy_root()).resolve()
    target = Path(target or paths.data_dir()).resolve()
    if target == source_root or target.is_relative_to(source_root):
        raise DataError('The writable data folder must be separate from the installation/source folder')
    target.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(target.parent / (target.name + '.migration.lock')):
        marker = target / MARKER
        if marker.exists():
            try: manifest = json.loads(marker.read_text(encoding='utf-8'))
            except (OSError, ValueError): raise DataError('The AppData migration record is unreadable; restore/review it before continuing') from None
            if not isinstance(manifest, dict) or manifest.get('layout_version') != 1:
                raise DataError('Unsupported saved-data layout; no files were changed')
            if any(not (target / name).is_file() for name in manifest.get('required_files', [])):
                raise DataError('Migrated saved data is missing. Restore the verified backup before importing invoices.')
            return {**manifest, 'status':'already_initialized', 'data_dir':str(target)}
        if target.exists() and any(target.iterdir()):
            raise DataError('AppData already contains files without a migration record. Review them first; nothing was overwritten.')
        legacy_data = source_root / 'data'
        settings_path = legacy_data / 'desktop-settings.json'
        old_settings = json.loads(settings_path.read_text(encoding='utf-8')) if settings_path.exists() else {}
        if not isinstance(old_settings, dict): raise DataError('Invalid desktop settings; migration stopped')
        configs = []
        default = source_root / 'config.local.json'
        if default.exists(): configs.append(default.resolve())
        configured = old_settings.get('config_file')
        if configured:
            selected = Path(configured)
            if not selected.is_absolute(): selected = source_root / selected
            if not selected.is_file(): raise DataError('The saved Salesflo configuration is missing; locate it before migrating')
            if selected.resolve() not in configs: configs.append(selected.resolve())
        has_legacy = legacy_data.exists() or bool(configs)
        if has_legacy: idle_check(source_root)
        stage = target.parent / ('.' + target.name + '-migration-' + uuid.uuid4().hex)
        with ExitStack() as locks:
            databases = sorted(legacy_data.glob('*.sqlite3')) if legacy_data.exists() else []
            for database in databases:
                lock = Path(str(database) + '.lock')
                if lock.exists(): locks.enter_context(FileLock(lock, create=False))
            stage.mkdir()
            try:
                for folder in ('sessions','browser-profiles','backups','configs'): (stage / folder).mkdir()
                stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:8]
                backup = stage / 'backups' / ('legacy-' + stamp)
                backup.mkdir()
                summaries = {}
                if legacy_data.exists():
                    (backup / 'data').mkdir()
                    for child in legacy_data.iterdir():
                        if child.suffix == '.lock' or child.name == 'desktop-settings.json': continue
                        if any(child.name == db.name + suffix for db in databases for suffix in ('-wal','-shm','-journal')): continue
                        if child in databases:
                            summaries[child.name] = snapshot_database(child, backup / 'data' / child.name)
                        else: copy_verified(child, backup / 'data' / child.name)
                    copy_verified(backup / 'data', stage / 'saved-data')
                    for child in (stage / 'saved-data').iterdir():
                        destination = stage / child.name
                        if destination.exists() and destination.is_dir():
                            for item in child.iterdir(): item.replace(destination / item.name)
                            child.rmdir()
                        else: child.replace(destination)
                    (stage / 'saved-data').rmdir()
                config_map = {}
                for index, config_path in enumerate(configs):
                    value = json.loads(config_path.read_text(encoding='utf-8'))
                    if not isinstance(value,dict): raise DataError('Invalid Salesflo configuration; migration stopped')
                    identity = paths.profile_id(config_path)
                    relative = Path('config.local.json') if config_path == default.resolve() else Path('configs') / identity / config_path.name
                    raw_backup = backup / 'configurations' / str(index) / config_path.name
                    copy_verified(config_path, raw_backup)
                    destination = stage / relative
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    value['browser_profile_id'] = identity
                    destination.write_text(json.dumps(value,indent=2),encoding='utf-8')
                    config_map[str(config_path)] = str(target / relative)
                    old_session = config_path.with_name(config_path.name + '.salesflo-session')
                    if old_session.exists():
                        copy_verified(old_session, raw_backup.with_name(raw_backup.name + '.salesflo-session'))
                        copy_verified(old_session, stage / 'sessions' / (identity + '.salesflo-session'))
                if not (stage / 'config.local.json').exists():
                    template = {'origin':'https://santex.salesflo.com','list_method':'POST','detail_method':'GET','cookies':{},'headers':{}}
                    (stage / 'config.local.json').write_text(json.dumps(template,indent=2),encoding='utf-8')
                settings = dict(old_settings)
                if settings_path.exists(): copy_verified(settings_path, backup / 'desktop-settings.original.json')
                if configured:
                    selected = Path(configured)
                    if not selected.is_absolute(): selected = source_root / selected
                    settings['config_file'] = config_map[str(selected.resolve())]
                else: settings['config_file'] = str(target / 'config.local.json')
                (stage / 'desktop-settings.json').write_text(json.dumps(settings,indent=2),encoding='utf-8')
                required = ['desktop-settings.json','config.local.json'] + [name for name in ('posting.sqlite3','review.sqlite3') if name in summaries]
                manifest = {'layout_version':1,'status':'migrated' if has_legacy else 'initialized',
                            'legacy_source':str(source_root),'created_at':datetime.now(timezone.utc).isoformat(),
                            'backup':str(target / 'backups' / backup.name),'databases':summaries,
                            'configurations':config_map,'required_files':required}
                (stage / MARKER).write_text(json.dumps(manifest,indent=2),encoding='utf-8')
                if target.exists(): target.rmdir()  # Only the previously verified empty directory.
                stage.replace(target)  # Publish the complete, verified tree at once.
                return {**manifest,'data_dir':str(target)}
            except Exception:
                # Keep failed staging copies for inspection; never delete source data.
                raise
