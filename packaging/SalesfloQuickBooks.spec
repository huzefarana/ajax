# Build a single windowed executable. Include code/runtime assets, never user data.
from pathlib import Path
from PyInstaller.utils.hooks import collect_all, collect_data_files

project = Path(SPECPATH).parent
playwright_data, playwright_binaries, playwright_imports = collect_all('playwright')
datas = playwright_data + collect_data_files('certifi') + collect_data_files(
    'salesflo_qb', includes=['quickbooks/*.ps1'])

analysis = Analysis(
    [str(project / 'packaging' / 'desktop_entry.py')],
    pathex=[str(project / 'src')],
    binaries=playwright_binaries,
    datas=datas,
    hiddenimports=playwright_imports,
    hookspath=[], hooksconfig={}, runtime_hooks=[],
    excludes=['pytest'], noarchive=False,
)
archive = PYZ(analysis.pure)
executable = EXE(
    archive, analysis.scripts, analysis.binaries, analysis.datas, [],
    name='SalesfloQuickBooks', console=False, debug=False,
    bootloader_ignore_signals=False, strip=False, upx=False,
    disable_windowed_traceback=False,
    version=str(project / 'packaging' / 'version_info.txt'),
)
