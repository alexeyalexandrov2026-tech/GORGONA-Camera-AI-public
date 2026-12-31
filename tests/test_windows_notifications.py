"""Notification transport failures and script/data separation; no real toasts."""

import base64
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from xml.etree import ElementTree

import pytest

from gorgona.alerting.base import AlertPayload
from gorgona.alerting.windows import WindowsNotifier
from gorgona.core.types import Event, EventType, Severity


@pytest.fixture
def notifier(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, 'winreg', MagicMock())
    monkeypatch.setattr('gorgona.alerting.windows.ensure_identity', lambda: tmp_path / 'app.lnk')
    monkeypatch.setattr('gorgona.alerting.windows.tempfile.gettempdir', lambda: str(tmp_path))
    return WindowsNotifier()


def payload(title):
    return AlertPayload(Event('test', 'test', EventType.SYSTEM_RECOVERED, Severity.INFO, 1),
                        None, title, 'body < & >')


def test_toast_text_is_data_not_powershell(notifier, monkeypatch):
    title = 'Test $(Write-Output INJECTED) ` " < & >'
    scripts = []

    def run(command, **kwargs):
        script = Path(command[-1]).read_text(encoding='utf-8')
        scripts.append(script)
        encoded = re.search(r"FromBase64String\('([^']+)'\)", script).group(1)
        xml = ElementTree.fromstring(base64.b64decode(encoded))
        assert xml.find('visual/binding/text').text == title
        assert xml.attrib['activationType'] == 'protocol'
        assert title not in script
        return SimpleNamespace(returncode=0, stderr='')

    monkeypatch.setattr('gorgona.alerting.windows.subprocess.run', run)
    notifier.send(payload(title))
    assert len(scripts) == 1
    assert list(notifier._tmp.glob('toast_*.ps1')) == []


def test_windows_rejection_is_reported_and_temp_script_removed(notifier, monkeypatch):
    monkeypatch.setattr(
        'gorgona.alerting.windows.subprocess.run',
        lambda *a, **k: SimpleNamespace(returncode=1, stderr='notifications disabled'),
    )
    with pytest.raises(RuntimeError, match='notifications disabled'):
        notifier.send(payload('Test'))
    assert list(notifier._tmp.glob('toast_*.ps1')) == []
