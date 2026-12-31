param(
    [ValidateSet('enable','disable')][string]$Mode = 'enable',
    [ValidateRange(1,65535)][int]$HttpsPort = 8843,
    [ValidateRange(1,65535)][int]$ChallengePort = 8844,
    [Parameter(Mandatory=$true)][string]$Program
)
$ErrorActionPreference = 'Stop'
$Program = (Resolve-Path -LiteralPath $Program).Path
if ($HttpsPort -eq $ChallengePort) { throw 'HTTPS and validation ports must differ' }
$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    $arguments = @('-NoProfile','-ExecutionPolicy','Bypass','-File',('"{0}"' -f $PSCommandPath),
        '-Mode',$Mode,'-HttpsPort',$HttpsPort,'-ChallengePort',$ChallengePort,'-Program',('"{0}"' -f $Program))
    $child = Start-Process powershell.exe -Verb RunAs -WindowStyle Hidden -ArgumentList $arguments -Wait -PassThru
    exit $child.ExitCode
}
$hash = [Security.Cryptography.SHA256]::Create()
$suffix = ([BitConverter]::ToString($hash.ComputeHash([Text.Encoding]::UTF8.GetBytes($Program.ToLower())))).Replace('-','').Substring(0,12)
$ruleName = "GORGONA-HTTPS-$suffix"
. (Join-Path $PSScriptRoot 'firewall_rules.ps1')
Set-DashboardFirewallRule $Mode $ruleName 'GORGONA direct HTTPS and certificate validation' $Program @($HttpsPort,$ChallengePort) 'Any'
