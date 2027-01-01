$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
$routes=Get-NetRoute -AddressFamily IPv4
$ports=@(foreach ($nic in Get-NetAdapter -Physical) {
    $idx=$nic.ifIndex
    if ($nic.Status -ne 'Up' -or $nic.InterfaceType -ne 6 -or $nic.Virtual) {continue}
    if ($routes | Where-Object {$_.ifIndex -eq $idx -and $_.DestinationPrefix -eq '0.0.0.0/0'}) {continue}
    $ips=@(Get-NetIPAddress -InterfaceIndex $idx -AddressFamily IPv4 -ErrorAction SilentlyContinue)
    if ($ips.Count -gt 1) {continue}
    $others=@($routes | Where-Object {$_.ifIndex -ne $idx -and $_.DestinationPrefix -ne '0.0.0.0/0'} | ForEach-Object {$_.DestinationPrefix})
    $peers=@(Get-NetNeighbor -InterfaceIndex $idx -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Where-Object {$_.State -in 'Reachable','Stale','Delay','Probe' -and $_.LinkLayerAddress -notin '','00-00-00-00-00-00'} |
        Select-Object -First 2 -ExpandProperty IPAddress)
    [pscustomobject]@{name=$nic.Name;guid=$nic.InterfaceGuid;local=[string]$ips[0].IPAddress;prefix=[int]$ips[0].PrefixLength;peers=$peers;routes=$others}
})
ConvertTo-Json -InputObject $ports -Compress
# ELEVATED
$ErrorActionPreference='Stop'
$env:PSModulePath=$PSHOME+'\Modules'
if ([DateTimeOffset]::UtcNow.ToUnixTimeSeconds() -gt $until) {exit 2}
$sys=[Environment]::SystemDirectory
Set-Location -LiteralPath $sys
$nic=@(Get-NetAdapter -Physical | Where-Object {[guid]$_.InterfaceGuid -eq $guid})
if ($nic.Count -ne 1 -or $nic[0].Status -ne 'Up' -or $nic[0].InterfaceType -ne 6 -or $nic[0].Virtual) {exit 2}
$idx=[int]$nic[0].ifIndex
function Assert-EmptyLink {
    $current=Get-NetAdapter -InterfaceIndex $idx
    if ([guid]$current.InterfaceGuid -ne $guid -or $current.Status -ne 'Up') {exit 2}
    $ip=@(Get-NetIPAddress -AddressFamily IPv4 -InterfaceIndex $idx -ErrorAction SilentlyContinue)
    if ($ip.Count -gt 1 -or ($ip.Count -and $ip[0].IPAddress -notlike '169.254.*')) {exit 2}
    if (Get-NetRoute -AddressFamily IPv4 | Where-Object {$_.ifIndex -eq $idx -and $_.DestinationPrefix -eq '0.0.0.0/0'}) {exit 2}
    $saved=Get-ItemProperty -LiteralPath ('HKLM:\SYSTEM\CurrentControlSet\Services\Tcpip\Parameters\Interfaces\'+$guid.ToString('B'))
    if (($saved.IPAddress | Where-Object {$_ -and $_ -ne '0.0.0.0'}) -or $saved.DefaultGateway) {exit 2}
    return [bool]$saved.EnableDHCP
}
$dhcp=Assert-EmptyLink
if ($listen) {
    # Limit the observation to this NIC and the first 42 bytes. Return only a unique ARP sender.
    $pkt=$sys+'\pktmon.exe'
    $mac=$nic[0].MacAddress
    if ($mac -notmatch '^([A-F0-9]{2}-){5}[A-F0-9]{2}$') {exit 2}
    $ids=@(& $pkt list | ForEach-Object {if ($_ -match ('^\s*(\d+)\s+'+$mac+'\s+')) {$Matches[1]}})
    if ($ids.Count -ne 1) {exit 3}
    $dir=Join-Path $sys ('LogFiles\Gorgona-'+[guid]::NewGuid())
    $null=New-Item -ItemType Directory -Path $dir
    $etl=Join-Path $dir 'link.etl'
    $cap=Join-Path $dir 'link.pcapng'
    try {
        $null=& $pkt start --capture --comp $ids[0] --pkt-size 42 --file-size 2 --file-name $etl
        if ($LASTEXITCODE) {throw 'Busy'}
        try {Start-Sleep -Seconds 18} finally {$null=& $pkt stop}
        $null=& $pkt etl2pcap $etl --out $cap
        if ($LASTEXITCODE -or (Get-Item -LiteralPath $cap).Length -gt 8MB) {throw 'No data'}
        $b=[IO.File]::ReadAllBytes($cap)
        $seen=@{}
        for ($i=0; $i+12 -le $b.Length; $i+=$len) {
            $len=[BitConverter]::ToUInt32($b,$i+4)
            if ($len -lt 12 -or $i+$len -gt $b.Length) {throw 'Invalid block'}
            if ([BitConverter]::ToUInt32($b,$i) -ne 6 -or $len -lt 76) {continue}
            $f=$i+28
            if ([BitConverter]::ToUInt32($b,$i+20) -ne 42) {continue}
            if ([BitConverter]::ToString($b,$f+12,10) -notin '08-06-00-01-08-00-06-04-00-01','08-06-00-01-08-00-06-04-00-02') {continue}
            $src=[BitConverter]::ToString($b,$f+6,6)
            if ($src -eq $mac -or $src -ne [BitConverter]::ToString($b,$f+22,6)) {continue}
            if ($b[$f+28] -notin 10,172,192) {continue}
            $ip=[Net.IPAddress]::NetworkToHostOrder([BitConverter]::ToInt32($b,$f+28))
            $seen[($src+'-'+$ip)]=$ip
        }
        if ($seen.Count -ne 1) {throw 'Ambiguous'}
        $result=@($seen.Values)[0]
    } finally {
        foreach ($path in @($cap,$etl)) {if (Test-Path -LiteralPath $path) {Remove-Item -LiteralPath $path}}
        [IO.Directory]::Delete($dir,$false)
    }
    exit $result
}
# Never configure Wi-Fi, a gateway or DNS. Roll back unless the actual HD peer replies.
$net=$sys+'\netsh.exe'
$currentRoutes=Get-NetRoute -AddressFamily IPv4
foreach ($route in $currentRoutes) {
    if ($route.ifIndex -eq $idx -or $route.DestinationPrefix -eq '0.0.0.0/0') {continue}
    $dest,$length=$route.DestinationPrefix.Split('/')
    $shift=32-[Math]::Min([int]$length,[int]$bits)
    $a=[Net.IPAddress]::NetworkToHostOrder([BitConverter]::ToInt32(([ipaddress]$dest).GetAddressBytes(),0))
    $b=[Net.IPAddress]::NetworkToHostOrder([BitConverter]::ToInt32(([ipaddress]$peer).GetAddressBytes(),0))
    if (($a -shr $shift) -eq ($b -shr $shift)) {exit 2}
}
$ok=$false
try {
    $null=& $net interface ipv4 set address name=$idx source=static address=$local/$bits gateway=none store=active
    if ($LASTEXITCODE) {throw 'Cannot set address'}
    Start-Sleep -Seconds 3
    $route=Find-NetRoute -RemoteIPAddress $peer
    if (@($route | Where-Object {$_.InterfaceIndex -ne $idx}).Count -or $local -notin $route.IPAddress) {throw 'Unexpected route'}
    $client=[Net.Sockets.TcpClient]::new([Net.IPEndPoint]::new([ipaddress]$local,0))
    try {
        if (!$client.ConnectAsync($peer,6002).Wait(2500)) {throw 'Timeout'}
        $stream=$client.GetStream()
        $watch=[Diagnostics.Stopwatch]::StartNew()
        $bytes=[byte[]]::new(36)
        $total=0
        while ($total -lt 36) {
            if ($watch.ElapsedMilliseconds -ge 2500) {throw 'Greeting timeout'}
            $stream.ReadTimeout=[Math]::Max(1,2500-[int]$watch.ElapsedMilliseconds)
            $n=$stream.Read($bytes,$total,36-$total)
            if (!$n) {throw 'Short reply'}
            $total+=$n
        }
        if ([BitConverter]::ToString($bytes,0,4) -ne '5A-5A-AA-55' -or [BitConverter]::ToUInt32($bytes,8) -ne 800 -or [BitConverter]::ToUInt32($bytes,24) -ne 0 -or [BitConverter]::ToUInt32($bytes,28) -ne 4) {throw 'Unknown device'}
    } finally {$client.Dispose()}
    $current=Get-NetAdapter -InterfaceIndex $idx
    if ([guid]$current.InterfaceGuid -ne $guid -or $current.Status -ne 'Up') {throw 'Adapter changed'}
    $null=& $net interface ipv4 set address name=$idx source=static address=$local/$bits gateway=none store=persistent
    if ($LASTEXITCODE) {throw 'Cannot save address'}
    $stored=Get-NetIPAddress -AddressFamily IPv4 -InterfaceIndex $idx -PolicyStore PersistentStore
    if ($stored.IPAddress -ne $local -or $stored.PrefixLength -ne $bits) {exit 8}
    $ok=$true
} finally {
    if (!$ok) {
        if ([guid](Get-NetAdapter -InterfaceIndex $idx).InterfaceGuid -ne $guid) {exit 8}
        if ($dhcp) {$null=& $net interface ipv4 set address name=$idx source=dhcp store=active}
        else {$null=& $net interface ipv4 delete address name=$idx address=$local store=active}
        if ($LASTEXITCODE) {exit 8}
    }
}
exit 0
