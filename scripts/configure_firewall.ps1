param(
    [ValidateSet('enable','disable')][string]$Mode,
    [ValidateRange(1,65535)][int]$Port,
    [Parameter(Mandatory=$true)][string]$Program
)
$ErrorActionPreference = 'Stop'
$Program = (Resolve-Path -LiteralPath $Program).Path
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($identity)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    $arguments = @('-NoProfile','-ExecutionPolicy','Bypass','-File',('"{0}"' -f $PSCommandPath),
                   '-Mode',$Mode,'-Port',$Port,'-Program',('"{0}"' -f $Program))
    try {
        $child = Start-Process powershell.exe -Verb RunAs -WindowStyle Hidden -ArgumentList $arguments -Wait -PassThru
        exit $child.ExitCode
    } catch { Write-Error 'Windows administrator approval was declined or unavailable'; exit 1 }
}
$hash = [Security.Cryptography.SHA256]::Create()
$suffix = ([BitConverter]::ToString($hash.ComputeHash([Text.Encoding]::UTF8.GetBytes($Program.ToLower())))).Replace('-','').Substring(0,12)
$ruleName = "GORGONA-LAN-$suffix"
. (Join-Path $PSScriptRoot 'firewall_rules.ps1')
Set-DashboardFirewallRule $Mode $ruleName 'GORGONA local camera dashboard' $Program @($Port) 'LocalSubnet'
