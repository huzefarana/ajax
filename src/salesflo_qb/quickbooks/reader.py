"""Reusable read-only bridge. Company sessions are released after each request."""
import atexit
import base64
import json
import os
from pathlib import Path
from queue import Empty, Queue
import subprocess
from threading import Lock, Thread

from ..domain import DataError
from .inspect import inspect_quickbooks


class QuickBooksReader:
    def __init__(self, *, timeout=180):
        self.timeout = timeout
        self.process = None
        self.lock = Lock()
        self.responses = None
        self._registered = False

    def __call__(self, *args, **kwargs):
        try:
            return inspect_quickbooks(*args, transport=self.request, **kwargs)
        except Exception:
            self.close()
            raise

    def _start(self):
        if self.process is not None and self.process.poll() is None:
            return
        self.close()
        windows = Path(os.environ.get('SystemRoot', r'C:\Windows'))
        shell = windows / 'SysWOW64/WindowsPowerShell/v1.0/powershell.exe'
        if not shell.is_file():
            shell = windows / 'System32/WindowsPowerShell/v1.0/powershell.exe'
        script = '$persistentBridge = $true\n' + Path(__file__).with_name('inspect.ps1').read_text(encoding='utf-8')
        command = base64.b64encode(script.encode('utf-16-le')).decode('ascii')
        self.process = subprocess.Popen(
            [str(shell), '-NoProfile', '-NonInteractive', '-EncodedCommand', command],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding='utf-8', creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        atexit.register(self.close)
        self._registered = True
        responses = self.responses = Queue()
        process = self.process

        def read():
            try:
                for line in process.stdout:
                    responses.put(line)
            except (OSError, ValueError):
                pass
            finally:
                responses.put(None)
        Thread(target=read, daemon=True).start()

    def request(self, requests, expected_company):
        with self.lock:
            try:
                self._start()
                self.process.stdin.write(json.dumps({'requests': requests, 'expected_company': expected_company}) + '\n')
                self.process.stdin.flush()
                response = self.responses.get(timeout=self.timeout)
                if response is None:
                    raise DataError('QuickBooks bridge stopped. Reconnect and try again.')
                return json.loads(response)
            except Empty as exc:
                raise DataError('QuickBooks inspection timed out. Check its authorization dialog, then reconnect.') from exc
            except OSError as exc:
                raise DataError('QuickBooks bridge is unavailable. Reconnect and try again.') from exc

    def close(self):
        if self._registered:
            atexit.unregister(self.close)
            self._registered = False
        process, self.process = self.process, None
        if process is None:
            return
        try:
            if process.stdin:
                process.stdin.close()  # EOF lets the bridge release COM normally.
            process.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            try:
                process.kill()
                process.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                pass
        finally:
            if process.stdout:
                process.stdout.close()
