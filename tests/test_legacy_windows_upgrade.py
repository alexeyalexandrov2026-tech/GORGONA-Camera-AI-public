"""Exercise the real PowerShell cold-upgrade guards without changing autostart."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.windows_only
SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "upgrade_legacy_windows.ps1"


def run_ps(tmp_path: Path, code: str) -> subprocess.CompletedProcess[str]:
    harness = tmp_path / "check.ps1"
    harness.write_text(
        "$ErrorActionPreference='Stop'\n"
        f". '{str(SCRIPT).replace(chr(39), chr(39) * 2)}' -Library -ValidationMode\n"
        + code,
        encoding="utf-8-sig",
    )
    return subprocess.run(
        ["powershell.exe", "-NoProfile", "-File", str(harness)],
        capture_output=True,
        text=True,
        timeout=30,
    )


@pytest.mark.parametrize(
    ("scenario", "message"),
    [
        ("same-boot", "Windows has not restarted"),
        ("live-process", "Installed processes are still running"),
        ("bad-hash", "Installer SHA256 does not match"),
    ],
)
def test_resume_refuses_unsafe_upgrade_and_restores_startup(
    tmp_path: Path, scenario: str, message: str
) -> None:
    result = run_ps(tmp_path, r"""
$script:StageRoot = Join-Path $PSScriptRoot 'stage'
New-Item -ItemType Directory -Path $script:StageRoot | Out-Null
$installerPath = Join-Path $script:StageRoot 'GORGONA-Lifecycle-Test-1.0.5.exe'
Set-Content -LiteralPath $installerPath -Value 'not an installer'
$state = [pscustomobject]@{ version=1; root=$script:InstallRoot; validation=$true;
    bootId='1'; hash=(Get-FileHash -LiteralPath $installerPath).Hash;
    startup=[pscustomobject]@{taskOwned=$false; registryOwned=$false};
    wasRunning=$false; status='queued'; installer=$installerPath }
$script:restores=0; $script:removes=0; $script:launches=0
function Restore-Startup($Snapshot) { $script:restores++ }
function Remove-OwnedRunOnce { $script:removes++ }
function Get-BootId { '2' }
function Get-OwnedProcesses { @() }
function Start-Process { $script:launches++; throw 'Installer must not run' }
""" + {
        "same-boot": "function Get-BootId { '1' }\n",
        "live-process": "function Get-OwnedProcesses { @([pscustomobject]@{ ProcessId=42 }) }\n",
        "bad-hash": "$state.hash = '0' * 64\n",
    }[scenario] + r"""
Save-State $state
try { Resume-Upgrade; throw 'Expected refusal' } catch {
    if ($_.Exception.Message -notlike '*""" + message + r"""*') { throw }
}
if ($script:restores -ne 1 -or $script:removes -ne 1 -or $script:launches -ne 0) {
    throw 'Unsafe action or missing recovery'
}
$receipt = Get-Content -LiteralPath (Join-Path $script:StageRoot 'result.json') -Raw |
    ConvertFrom-Json
if ($receipt.installation -ne 'failed' -or $null -ne $receipt.installerExitCode) {
    throw 'False success receipt'
}
Write-Output 'PASS'
""")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "PASS" in result.stdout


def test_foreign_registry_journal_is_rejected(tmp_path: Path) -> None:
    result = run_ps(tmp_path, r"""
$script:StageRoot=Join-Path $PSScriptRoot 'stage'
New-Item -ItemType Directory -Path $script:StageRoot | Out-Null
$state=[pscustomobject]@{version=1; root=$script:InstallRoot; validation=$true; bootId='1';
    installer=(Join-Path $script:StageRoot 'GORGONA-Lifecycle-Test-1.0.5.exe');
    startup=[pscustomobject]@{registryOwned=$true; registryTarget='foreign.exe'} }
Save-State $state
try { Read-State | Out-Null; throw 'Expected refusal' } catch {
    if ($_.Exception.Message -ne 'Foreign registry target in journal') { throw }
}
Write-Output 'PASS'
""")
    assert result.returncode == 0, result.stdout + result.stderr


def test_recover_wont_relaunch_setup_or_count_the_ui(tmp_path: Path) -> None:
    result = run_ps(tmp_path, r"""
$script:InstallRoot = $PSScriptRoot
$script:StageRoot = $PSScriptRoot
$script:starts = 0
$script:restores = 0
$script:busy = $true
$script:state = [pscustomobject]@{status='installing'; startup=$null; wasRunning=$true}
function Read-State { $script:state }
function Save-State($State) { $script:state = $State }
function Get-UpgradeInstallers { if ($script:busy) { @('busy') } }
function Restore-Startup { $script:restores++ }
function Remove-OwnedRunOnce { }
function Test-MonitorHealth { $true }
function Get-OwnedProcesses {
    @([pscustomobject]@{ ExecutablePath = (Join-Path $PSScriptRoot 'desktop\desktop.exe');
        CommandLine = 'desktop.exe' })
}
function Start-Process {
    param($FilePath, $ArgumentList, $WorkingDirectory, $WindowStyle)
    if ($FilePath -ne (Join-Path $PSScriptRoot 'runtime\pythonw.exe')) {
        throw 'Wrong recovery target'
    }
    $script:starts++
}
try { Recover-Upgrade; throw 'Expected refusal' } catch {
    if ($_.Exception.Message -notlike 'Installer still active*') { throw }
}
if ($script:restores -ne 0) { throw 'Unsafe recovery' }
function Assert-PlainPath { }
function Test-Path($LiteralPath, $PathType) { return $PathType -eq 'Leaf' }
$script:busy = $false
Recover-Upgrade
if ($script:starts -ne 1 -or $script:restores -ne 1 -or
    $script:state.status -ne 'startup-restored') {
    throw 'Incorrect recovery'
}
""")
    assert result.returncode == 0, result.stdout + result.stderr


def test_firewall_swap_preserves_the_previous_rule_on_failure(tmp_path: Path) -> None:
    rules = SCRIPT.with_name("firewall_rules.ps1")
    result = run_ps(tmp_path, f". '{rules}'\n" + r"""
$script:old = [pscustomobject]@{Name='local'; DisplayName='dashboard'; Enabled='True';
  Action='Allow'; Direction='Inbound'; Profile='Private'; EdgeTraversalPolicy='Block'}
$script:new = $script:old.PSObject.Copy()
$script:new.Name = 'local-next'
$script:removed = ''
function Get-NetFirewallRule($Name) { if ($Name) { $script:new } else { $script:old } }
function New-NetFirewallRule { $script:new }
function Get-NetFirewallApplicationFilter { process { [pscustomobject]@{Program='test.exe'} } }
function Get-NetFirewallAddressFilter { process {
    [pscustomobject]@{RemoteAddress=$script:address}
} }
function Get-NetFirewallPortFilter { process {
    $port = if ($_.Name -eq 'local') { '80' } else { '8080' }
    [pscustomobject]@{Protocol='TCP'; LocalPort=$port}
} }
function Remove-NetFirewallRule { process { $script:removed += $_.Name } }
$script:address = 'Any'
try {
    Set-DashboardFirewallRule enable local dashboard test.exe 8080 LocalSubnet
    throw 'Expected refusal'
} catch { if ($_.Exception.Message -ne 'Firewall verification failed') { throw } }
if ($script:removed -ne 'local-next') { throw 'Previous rule lost' }
$script:removed = ''
$script:address = 'LocalSubnet'
Set-DashboardFirewallRule enable local dashboard test.exe 8080 LocalSubnet
if ($script:removed -ne 'local') { throw 'Replacement not verified' }
""")
    assert result.returncode == 0, result.stdout + result.stderr


def test_changed_runonce_is_preserved(tmp_path: Path) -> None:
    result = run_ps(tmp_path, r"""
$script:removed=$false
function Get-RegistryValue { 'foreign command' }
function Remove-ItemProperty { $script:removed=$true }
try { Remove-OwnedRunOnce; throw 'Expected refusal' } catch {
    if ($_.Exception.Message -notlike 'RunOnce entry changed*') { throw }
}
if ($script:removed) { throw 'Foreign RunOnce entry deleted' }
Write-Output 'PASS'
""")
    assert result.returncode == 0, result.stdout + result.stderr


def test_validation_rejects_production_installer(tmp_path: Path) -> None:
    installer = tmp_path / "GORGONA-Setup-1.0.5.exe"
    installer.write_bytes(b"fixture")
    result = run_ps(tmp_path, r"""
$path=Join-Path $PSScriptRoot 'GORGONA-Setup-1.0.5.exe'
try {
    Assert-Installer $path (Get-FileHash -LiteralPath $path).Hash
    throw 'Expected refusal'
} catch {
    if ($_.Exception.Message -ne 'Validation must use its separate installer AppId') { throw }
}
Write-Output 'PASS'
""")
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("interrupted", [False, True])
def test_installer_failure_only_restarts_intact_monitor(tmp_path: Path, interrupted: bool) -> None:
    for name in ("runtime/pythonw.exe", "scripts/run_service.py", "config/gorgona.yaml"):
        path = tmp_path / name
        path.parent.mkdir()
        path.touch()
    if interrupted:
        (tmp_path / ".gorgona-install-backup").mkdir()
    result = run_ps(tmp_path, r"""
$script:InstallRoot=$PSScriptRoot
function Get-UpgradeInstallers($State) { @() }
$script:StageRoot=Join-Path $PSScriptRoot 'stage'
New-Item -ItemType Directory -Path $script:StageRoot | Out-Null
$installerPath=Join-Path $script:StageRoot 'GORGONA-Lifecycle-Test-1.0.5.exe'
Set-Content -LiteralPath $installerPath -Value 'fixture'
$state=[pscustomobject]@{version=1; root=$script:InstallRoot; validation=$true; bootId='1';
    installer=$installerPath; hash=(Get-FileHash -LiteralPath $installerPath).Hash;
    startup=[pscustomobject]@{taskOwned=$false; registryOwned=$false};
    wasRunning=$true; status='queued'}
$script:restores=0; $script:removes=0; $script:starts=0
function Get-BootId { '2' }
function Get-OwnedProcesses { @() }
function Restore-Startup($Snapshot) { $script:restores++ }
function Remove-OwnedRunOnce { $script:removes++ }
function Start-Process {
    param($FilePath, $ArgumentList, [switch]$PassThru, $WorkingDirectory, $WindowStyle)
    if ($PassThru) {
        $process=[pscustomobject]@{ExitCode=7}
        $process | Add-Member ScriptMethod WaitForExit { }
        return $process
    }
    if ($FilePath -ne (Join-Path $script:InstallRoot 'runtime\pythonw.exe')) {
        throw 'Wrong recovery process'
    }
    $script:starts++
}
Save-State $state
try { Resume-Upgrade; throw 'Expected failure' } catch {
    if ($_.Exception.Message -notlike '*Installer failed with exit code 7*') { throw }
}
if (Test-Path -LiteralPath (Join-Path $PSScriptRoot '.gorgona-install-backup')) {
    if ($script:restores -or $script:removes -or $script:starts) { throw 'Unsafe startup' }
    if ((Read-State).status -ne 'recovery-required') { throw 'Missing recovery state' }
    exit 0
}
if ($script:restores -ne 1 -or $script:removes -ne 1 -or $script:starts -ne 1) {
    throw 'Failed-install recovery incomplete'
}
$receipt=Get-Content -LiteralPath (Join-Path $script:StageRoot 'result.json') -Raw |
    ConvertFrom-Json
if ($receipt.installerExitCode -ne 7 -or $receipt.installation -ne 'failed' -or
    $receipt.health -ne 'NOT TESTED') { throw 'False PASS' }
Write-Output 'PASS'
""")
    assert result.returncode == 0, result.stdout + result.stderr


def test_firewall_readback_normalizes_port_types_without_widening_scope(tmp_path: Path) -> None:
    rules = SCRIPT.with_name("firewall_rules.ps1")
    result = run_ps(tmp_path, f". '{rules}'\n" + r"""
$rule = [pscustomobject]@{Enabled='True'; Action='Allow'; Direction='Inbound';
    Profile='Private'; EdgeTraversalPolicy='Block'}
function Get-NetFirewallApplicationFilter { process { [pscustomobject]@{Program='test.exe'} } }
function Get-NetFirewallAddressFilter { process { [pscustomobject]@{RemoteAddress='Any'} } }
function Get-NetFirewallPortFilter { process {
    [pscustomobject]@{Protocol='TCP'; LocalPort=$script:actual}
} }
$script:actual = @('10001','8843')
if (-not (Test-DashboardFirewallRule $rule test.exe @(8843,10001) Any)) { throw 'Port order' }
$script:actual += '443'
if (Test-DashboardFirewallRule $rule test.exe @(8843,10001) Any) { throw 'Wider filter' }
""")
    assert result.returncode == 0, result.stdout + result.stderr


def test_unhealthy_upgrade_can_be_recovered_without_reinstalling(tmp_path: Path) -> None:
    for name in ("runtime/pythonw.exe", "scripts/run_service.py", "config/gorgona.yaml"):
        path = tmp_path / name
        path.parent.mkdir()
        path.touch()
    result = run_ps(tmp_path, r"""
$script:StageRoot = $PSScriptRoot
$script:InstallRoot = $PSScriptRoot
$script:state = [pscustomobject]@{status='queued'; bootId='1'; wasRunning=$true;
    installer='fixture'; hash='fixture'; startup=$null}
function Read-State { $script:state }
function Save-State($State) { $script:state = $State }
function Get-BootId { '2' }
function Assert-PlainPath {}
function Assert-Installer {}
function Get-OwnedProcesses {}
function Get-UpgradeInstallers {}
function Restore-Startup {}
function Remove-OwnedRunOnce {}
function Start-PreviousMonitor {}
function Test-MonitorHealth { $false }
function Start-Process {
    $proc = [pscustomobject]@{ExitCode=0}
    $proc | Add-Member ScriptMethod WaitForExit { }
    $proc
}
try { Resume-Upgrade; throw 'Expected refusal' }
catch { if ($_.Exception.Message -notlike 'Installed, but startup*') { throw } }
if ($script:state.status -ne 'recovery-required') { throw 'Cannot resume failed readiness' }
function Test-MonitorHealth { $true }
function Start-Process { throw 'Installer should never be relaunched' }
Recover-Upgrade
if ($script:state.status -ne 'startup-restored') { throw 'Recovery failed' }
""")
    assert result.returncode == 0, result.stdout + result.stderr
