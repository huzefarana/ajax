import base64
import io
import json
import os
from pathlib import Path
from queue import Queue
import subprocess

import pytest

from salesflo_qb.domain import DataError
from salesflo_qb.quickbooks import reader
from salesflo_qb.quickbooks.inspect import query_xml


def test_reader_reuses_process_and_sends_expected_company(monkeypatch):
    processes = []
    class Process:
        def __init__(self, *args, **kwargs):
            assert kwargs['stderr'] == subprocess.DEVNULL
            self.stdin = io.StringIO()
            self.stdout = io.StringIO('{"request":1}\n{"request":2}\n')
            self.returncode = None
            processes.append(self)
        def poll(self): return self.returncode
        def wait(self, **kwargs): self.returncode = 0
    monkeypatch.setattr(reader.subprocess, 'Popen', Process)
    bridge = reader.QuickBooksReader()
    try:
        assert bridge.request({'Company': query_xml('Company')}, 'A.qbw') == {'request': 1}
        assert bridge.request({'Company': query_xml('Company')}, 'A.qbw') == {'request': 2}
        assert len(processes) == 1
        packets = [json.loads(line) for line in processes[0].stdin.getvalue().splitlines()]
        assert [packet['expected_company'] for packet in packets] == ['A.qbw', 'A.qbw']
        assert all(set(packet['requests']) == {'Company'} for packet in packets)
    finally:
        bridge.close()
    assert processes[0].stdin.closed and bridge.process is None


@pytest.mark.parametrize('failure', ['timeout', 'eof', 'invalid', 'company'])
def test_reader_discards_failed_worker(monkeypatch, failure):
    bridge = reader.QuickBooksReader(timeout=0.01)
    responses = Queue()
    if failure == 'eof': responses.put(None)
    if failure == 'invalid': responses.put('not json')
    if failure == 'company': responses.put(json.dumps({'stage': 'company verification', 'hresult': '1'}))
    bridge.responses = responses
    monkeypatch.setattr(bridge, '_start', lambda: None)
    class Process:
        stdin = io.StringIO()
        stdout = io.StringIO()
        def wait(self, **kwargs): pass
    process = bridge.process = Process()
    with pytest.raises(DataError):
        bridge(include_lists=False)
    assert bridge.process is None and process.stdin.closed


@pytest.mark.parametrize('wrong_company', [False, True])
def test_powershell_bridge_reuses_connection_but_releases_company_sessions(wrong_company):
    if os.name != 'nt': pytest.skip('Windows PowerShell bridge')
    shell = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    if not shell.is_file(): pytest.skip('Windows PowerShell unavailable')
    script = Path(reader.__file__).with_name('inspect.ps1').read_text(encoding='utf-8')
    # Replace COM activation and release with an in-memory fake. This executes
    # the real protocol/session loop without contacting installed QuickBooks.
    script = script.replace('New-Object -ComObject QBXMLRP2.RequestProcessor', '$fakeProcessor')
    script = script.replace('[QuickBooksReadOnly]::Set($processor.AuthPreferences)', '$null = $null')
    script = script.replace('[Runtime.InteropServices.Marshal]::FinalReleaseComObject($processor)', '$null')
    assert 'New-Object -ComObject' not in script
    fake = r'''
$persistentBridge = $true
$fakeProcessor = [pscustomobject]@{ opens=0; sessions=0; ends=0 }
$fakeProcessor | Add-Member ScriptMethod OpenConnection2 { param($id,$name,$mode) $this.opens++ }
$fakeProcessor | Add-Member ScriptMethod BeginSession { param($file,$mode) $this.sessions++; return 'ticket' }
$fakeProcessor | Add-Member ScriptMethod EndSession { param($ticket) $this.ends++ }
$fakeProcessor | Add-Member ScriptMethod CloseConnection { }
$fakeProcessor | Add-Member ScriptMethod GetCurrentCompanyFileName { param($ticket) return 'C:\Test\Sandbox.qbw' }
$fakeProcessor | Add-Member ScriptMethod QBXMLVersionsForSession { param($ticket) return @('6.0') }
$fakeProcessor | Add-Member ScriptMethod ProcessRequest {
    param($ticket,$xml)
    return ('<QBXML><QBXMLMsgsRs><CompanyQueryRs statusCode="0"><CompanyRet><CompanyName>' +
        $this.opens + ',' + $this.sessions + ',' + $this.ends +
        '</CompanyName></CompanyRet></CompanyQueryRs></QBXMLMsgsRs></QBXML>')
}
'''
    packet = {'requests': {'Company': query_xml('Company')}, 'expected_company': r'C:\Test\Sandbox.qbw'}
    second = dict(packet, expected_company=r'C:\Other.qbw') if wrong_company else packet
    command = base64.b64encode((fake + script).encode('utf-16-le')).decode('ascii')
    result = subprocess.run([str(shell), '-NoProfile', '-NonInteractive', '-EncodedCommand', command],
                            input=json.dumps(packet) + '\n' + json.dumps(second) + '\n',
                            capture_output=True, text=True, encoding='utf-8', timeout=30)
    messages = [json.loads(line) for line in result.stdout.splitlines()]
    assert len(messages) == 2, result.stderr
    assert '1,1,0' in messages[0]['responses']['Company'][0]
    if wrong_company:
        assert result.returncode == 2
        assert messages[1]['stage'] == 'company verification'
        assert 'responses' not in messages[1]
    else:
        assert result.returncode == 0, result.stderr
        assert '1,2,1' in messages[1]['responses']['Company'][0]
