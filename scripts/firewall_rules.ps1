# Switch between two installation-scoped rules. Keep the working rule until
# all Windows Firewall filters of its replacement have been read back.
function Test-DashboardFirewallRule($Rule, [string]$Program, [int[]]$Ports, [string]$Address) {
    $port = $Rule | Get-NetFirewallPortFilter -ErrorAction Stop
    $application = $Rule | Get-NetFirewallApplicationFilter -ErrorAction Stop
    $network = $Rule | Get-NetFirewallAddressFilter -ErrorAction Stop
    $actual = @($port.LocalPort | ForEach-Object { [string]$_ } | Sort-Object)
    $expected = @($Ports | ForEach-Object { [string]$_ } | Sort-Object)
    return ($Rule.Enabled -eq 'True' -and $Rule.Action -eq 'Allow' -and
            $Rule.Direction -eq 'Inbound' -and $Rule.Profile -eq 'Private' -and
            $Rule.EdgeTraversalPolicy -eq 'Block' -and $port.Protocol -eq 'TCP' -and
            ($actual -join ',') -eq ($expected -join ',') -and
            $application.Program -ieq $Program -and ($network.RemoteAddress -join ',') -eq $Address)
}

function Set-DashboardFirewallRule {
    param([ValidateSet('enable','disable')][string]$Mode, [string]$Name,
          [string]$DisplayName, [string]$Program, [int[]]$Ports, [string]$Address)
    $names = @($Name, "$Name-next")
    $previous = @(Get-NetFirewallRule -ErrorAction Stop | Where-Object { $_.Name -in $names })
    foreach ($rule in $previous) {
        $app = $rule | Get-NetFirewallApplicationFilter -ErrorAction Stop
        if ($app.Program -ine $Program -or $rule.DisplayName -ne $DisplayName) {
            throw 'Foreign firewall rule with the requested name'
        }
    }
    if ($Mode -eq 'disable') {
        foreach ($rule in $previous) { $rule | Remove-NetFirewallRule -ErrorAction Stop }
        return
    }
    foreach ($rule in $previous) {
        if (Test-DashboardFirewallRule $rule $Program $Ports $Address) {
            foreach ($other in $previous) {
                if ($other.Name -ne $rule.Name) { $other | Remove-NetFirewallRule -ErrorAction Stop }
            }
            return
        }
    }
    if ($previous.Count -gt 1) { throw 'Ambiguous previous firewall rules. Review both before replacing.' }
    $newName = if ($previous.Count -and $previous[0].Name -eq $Name) { "$Name-next" } else { $Name }
    $created = New-NetFirewallRule -Name $newName -DisplayName $DisplayName -Direction Inbound `
        -Action Allow -Protocol TCP -LocalPort $Ports -Program $Program -Profile Private `
        -RemoteAddress $Address -EdgeTraversalPolicy Block -ErrorAction Stop
    try {
        $candidate = Get-NetFirewallRule -Name $newName -ErrorAction Stop
        if (-not (Test-DashboardFirewallRule $candidate $Program $Ports $Address)) {
            throw 'Firewall verification failed'
        }
        foreach ($rule in $previous) { $rule | Remove-NetFirewallRule -ErrorAction Stop }
    } catch {
        $created | Remove-NetFirewallRule -ErrorAction Stop
        throw
    }
}
