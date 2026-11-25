import json
import subprocess
import sys

import pytest
import requests

from salesflo_qb.cli import main


def test_demo_preview_and_reports_without_network(tmp_path, monkeypatch, capsys):
    def forbidden(*args, **kwargs):
        pytest.fail("Offline workflow attempted network access")
    monkeypatch.setattr(requests.Session, "request", forbidden)
    args = ["--db", str(tmp_path / "data" / "demo.sqlite3")]
    assert main(args + ["demo"]) == 0
    assert "SYNTHETIC" in capsys.readouterr().out
    assert main(args + ["demo"]) == 0
    capsys.readouterr()
    assert main(args + ["preview", "--company", "DEMO"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert len(report["invoices"]) == 1
    assert len(report["invoices"][0]["invoice"]["details"]["lines"]) == 4
    assert all(not i["real_post_ready"] for i in report["invoices"])
    for format in ("json", "csv"):
        path = tmp_path / ("dry-run." + format)
        assert main(args + ["dry-run", "--company", "DEMO", "--output", str(path), "--format", format]) == 0
        assert path.exists() and "NOT IMPORTED" in path.read_text(encoding="utf-8-sig")
    assert main(args + ["mappings", "export", "--company", "DEMO", "--file", str(tmp_path / "mappings.csv")]) == 0
    assert main(args + ["runs"]) == 0


def test_sync_command_is_not_exposed():
    from salesflo_qb.cli import parser
    with pytest.raises(SystemExit):
        parser().parse_args(["sync"])


def test_no_windows_imports_or_network_in_offline_subprocess(tmp_path):
    code = '''
import importlib.abc, sys
class NoWindows(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in ('win32com', 'pythoncom', 'pywintypes'):
            raise RuntimeError('Windows-only import in offline flow')
sys.meta_path.insert(0, NoWindows())
import requests
requests.Session.request = lambda *a, **k: (_ for _ in ()).throw(RuntimeError('Network in offline flow'))
from salesflo_qb.cli import main
raise SystemExit(main(['--db', sys.argv[1], 'demo']))
'''
    result = subprocess.run([sys.executable, "-c", code, str(tmp_path / "demo.sqlite3")], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "NOT IMPORTED" in result.stdout
