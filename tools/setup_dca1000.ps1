<#
tools/setup_dca1000.ps1

Sets up this Windows PC for the DCA1000EVM - the network and the USB - checks it, and
puts everything back as it was:

    LAN    the wired adapter to the DCA1000 - built in, or a USB / USB-C / Thunderbolt
           dongle or dock - gets 192.168.33.30 / 255.255.255.0, no DHCP and no gateway (the
           DCA1000 is 192.168.33.180); inbound UDP 4096 (config) and 4098 (data) from it
           allowed through the firewall, program block rules that would override that
           (python.exe, DARTscope.exe, mmWave Studio, DCA1000EVM_CLI_*) switched off; the
           adapter's power saving off and its receive buffers at maximum (lost packets
           otherwise)
    USB    drivers for the DCA1000's FTDI (0451:FD03, from mmWave Studio), the
           IWR6843AOPEVM's CP2105 (10C4:EA70) and the XDS110 (0451:BEF3, from UniFlash or
           CCS); USB selective suspend off in the power plan
    check  mmWave Studio / DCA1000 CLI not running, then 'python -m acquisition check'

    powershell -ExecutionPolicy Bypass -File tools\setup_dca1000.ps1              set up + check
    powershell -ExecutionPolicy Bypass -File tools\setup_dca1000.ps1 -CheckOnly   only look
    powershell -ExecutionPolicy Bypass -File tools\setup_dca1000.ps1 -Revert      as it was before
    ... -Adapter "Ethernet 2"     the adapter to use when there are more wired ones

Which port: the one the DCA1000 answers on. Adapters with a gateway or an address of
another network carry the internet or a LAN (Wi-Fi, a cable, a dock) and are never touched;
the other wired ones with a link get the address in turn and are asked for the DCA1000's
FPGA version; the address stays only where it answers, and moves there from a port this
script set up before. -Adapter skips the search.

(python -m tools.setup_dca1000 check|setup|revert runs this on Windows, and does the same
on Linux and macOS.)

Setting up needs administrator rights; the script asks for them itself. Before it changes
a setting it writes the setting's old value to %LOCALAPPDATA%\DARTscope\setup_dca1000_state.json
(-StateFile another) - only the
first time, so setting up twice still reverts to what was there before the first. -Revert
restores those values and deletes the file. Installed drivers stay (mmWave Studio needs
them as well).

Authors: Daniel Barvik, Dan Hruby, and AI
#>
[CmdletBinding()]
param(
    [string]$Adapter,
    [switch]$CheckOnly,
    [Alias("Undo")][switch]$Revert,
    [string]$HostIp = "192.168.33.30",
    [string]$DcaIp = "192.168.33.180",
    [int[]]$Ports = @(4096, 4098),
    [string]$StateFile,             # default %LOCALAPPDATA%\DARTscope\setup_dca1000_state.json
    [string]$LogFile                # a transcript of the output (DARTscope's Configure devices reads it)
)

$ErrorActionPreference = "Stop"
$RuleName = "DARTscope DCA1000 UDP"
# the user's folder, not this script's: DARTscope.exe runs it from a temporary folder
if (-not $StateFile) {
    $StateFile = Join-Path $env:LOCALAPPDATA "DARTscope\setup_dca1000_state.json"
    $old = Join-Path $PSScriptRoot "setup_dca1000_state.json"          # where earlier versions kept it
    if ((Test-Path $old) -and -not (Test-Path $StateFile)) {
        New-Item -ItemType Directory -Force (Split-Path $StateFile) | Out-Null
        Move-Item $old $StateFile
    }
}
New-Item -ItemType Directory -Force (Split-Path $StateFile) -ErrorAction SilentlyContinue | Out-Null
$RepoRoot = Split-Path $PSScriptRoot -Parent
$Programs = "python", "pythonw", "DARTscope", "mmWaveStudio", "DCA1000EVM_CLI_Record", "DCA1000EVM_CLI_Control"

# USB selective suspend in the power plan (subgroup USB settings / setting selective suspend)
$UsbSubgroup = "2a737441-1930-4402-8d77-b2bebba308a3"
$UsbSuspend = "48e6b7a6-50f5-4782-a5d4-53bb8f07e226"

$Devices = @(
    @{ Id = "VID_0451&PID_FD03"; Name = "DCA1000EVM FTDI (AR-DevPack-EVM-012)"; Inf = "ftdibus.inf", "ftdiport.inf"; Need = $true },
    @{ Id = "VID_10C4&PID_EA70"; Name = "IWR6843AOPEVM CP2105 (radar UART)"; Inf = "silabser.inf"; Need = $false },
    @{ Id = "VID_0451&PID_BEF3"; Name = "XDS110 (ISK/ODS boards, cascade JTAG)"; Inf = "xds110_ports.inf", "xds110_debug.inf"; Need = $false }
)

$script:Problems = New-Object System.Collections.Generic.List[string]

function Ok($msg)   { Write-Host "  OK    $msg" -ForegroundColor Green }
function Info($msg) { Write-Host "  ..    $msg" }
function Done($msg) { Write-Host "  SET   $msg" -ForegroundColor Cyan }
function Fail($msg) { Write-Host "  FAIL  $msg" -ForegroundColor Red; $script:Problems.Add($msg) }
function Warn($msg) { Write-Host "  WARN  $msg" -ForegroundColor Yellow }
function Section($msg) { Write-Host ""; Write-Host "== $msg" -ForegroundColor White }

function Test-Admin {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    return (New-Object Security.Principal.WindowsPrincipal $id).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

# --- the state: old values, kept from the first set-up until a revert ------------------------

function Load-State {
    if (Test-Path $StateFile) {
        $s = Get-Content $StateFile -Raw | ConvertFrom-Json
        if ($s.os -eq "windows") { return $s }
    }
    return $null
}

function Remember($key, $value) {
    $s = Load-State
    if (-not $s) { $s = [pscustomobject]@{ os = "windows"; created = (Get-Date).ToString("s") } }
    if ($s.PSObject.Properties.Name -contains $key) { return }
    $s | Add-Member -NotePropertyName $key -NotePropertyValue $value
    $s | ConvertTo-Json -Depth 6 | Out-File $StateFile -Encoding utf8
}

function Forget($key) {
    $s = Load-State
    if (-not $s) { return }
    $s.PSObject.Properties.Remove($key)
    $s | ConvertTo-Json -Depth 6 | Out-File $StateFile -Encoding utf8
}

# --- elevation -------------------------------------------------------------------------------

if (-not $CheckOnly -and -not (Test-Admin)) {
    Write-Host "Administrator rights are needed to change the network and drivers - asking for them..."
    $argList = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-NoExit", "-File", "`"$PSCommandPath`"")
    if ($Adapter) { $argList += @("-Adapter", "`"$Adapter`"") }
    if ($Revert) { $argList += "-Revert" }
    $argList += @("-StateFile", "`"$StateFile`"")              # the same user's folder after elevation
    if ($LogFile) { $argList += @("-LogFile", "`"$LogFile`"") }
    if ($HostIp -ne "192.168.33.30") { $argList += @("-HostIp", $HostIp) }
    if ($DcaIp -ne "192.168.33.180") { $argList += @("-DcaIp", $DcaIp) }
    try {
        Start-Process powershell.exe -Verb RunAs -ArgumentList $argList | Out-Null
        Write-Host "Continued in the new administrator window."
    } catch {
        Write-Host "Not elevated: $($_.Exception.Message). Run again with -CheckOnly to only look." -ForegroundColor Red
        exit 1
    }
    exit 0
}

if ($LogFile) { Start-Transcript -Path $LogFile -Force | Out-Null }

function Finish([int]$code) {
    if ($LogFile) { try { Stop-Transcript | Out-Null } catch { } }
    exit $code
}

# --- the wired adapter -----------------------------------------------------------------------

function Get-WiredAdapters {
    # built-in ports and USB / USB-C / Thunderbolt Ethernet dongles and docks alike; some of
    # those report no medium (NdisPhysicalMedium 0), so those count when they say Ethernet
    Get-NetAdapter -Physical -ErrorAction SilentlyContinue | Where-Object {
        $_.InterfaceDescription -notmatch "Hyper-V|VirtualBox|VMware|TAP|Bluetooth|Wi-?Fi|Wireless|WLAN|802\.11" -and
        ($_.NdisPhysicalMedium -eq 14 -or
         ($_.NdisPhysicalMedium -eq 0 -and $_.InterfaceDescription -match "Ethernet|GbE|LAN|ASIX|AX88|RTL81|Dock|USB"))
    }
}

function Get-Bus($a) {
    if ($a.PnPDeviceID -match "^USB") { "USB" } elseif ($a.PnPDeviceID -match "^PCI") { "PCI" } else { ($a.PnPDeviceID -split "\\")[0] }
}

function Has-HostIp($a) {
    [bool](Get-NetIPAddress -InterfaceIndex $a.ifIndex -AddressFamily IPv4 -IPAddress $HostIp -ErrorAction SilentlyContinue)
}

function Test-OtherNetwork($a) {
    # a gateway or an address of another network: this adapter carries the internet or a LAN
    # (Wi-Fi, a cable, a dock - whatever people have) and is never touched
    if (Get-NetRoute -InterfaceIndex $a.ifIndex -DestinationPrefix "0.0.0.0/0" -ErrorAction SilentlyContinue) { return $true }
    [bool](Get-NetIPAddress -InterfaceIndex $a.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue |
           Where-Object { $_.IPAddress -ne $HostIp -and $_.IPAddress -notlike "169.254.*" })
}

function Test-Dca {
    # READ_FPGA_VERSION from $HostIp:4096; the DCA1000 answers to that port. The FPGA version,
    # "busy" when another program (DARTscope's Measure tab) holds the port, $null without answer
    $u = New-Object System.Net.Sockets.UdpClient
    try {
        try { $u.Client.Bind((New-Object System.Net.IPEndPoint ([System.Net.IPAddress]::Parse($HostIp)), $Ports[0])) }
        catch {
            $code = $_.Exception.InnerException.ErrorCode
            if ($code -eq 10048 -or $code -eq 10013) { return "busy" }       # in use / exclusive
            return $null                                                     # the address not (yet) usable
        }
        $u.Client.ReceiveTimeout = 1000
        $pkt = [byte[]](0x5A, 0xA5, 0x0E, 0x00, 0x00, 0x00, 0xAA, 0xEE)
        for ($i = 0; $i -lt 3; $i++) {
            [void]$u.Send($pkt, $pkt.Length, $DcaIp, $Ports[0])
            try {
                $ep = New-Object System.Net.IPEndPoint ([System.Net.IPAddress]::Any), 0
                $r = $u.Receive([ref]$ep)
                if ($r.Length -ge 8 -and $r[0] -eq 0x5A -and $r[1] -eq 0xA5 -and $r[2] -eq 0x0E) {
                    $st = [int]$r[4] + 256 * [int]$r[5]
                    return "{0}.{1}" -f ($st -band 0x7F), (($st -shr 7) -band 0x7F)
                }
            } catch { }
        }
        return $null
    } finally { $u.Close() }
}

function Set-DcaIp($a) {
    # remembers the adapter's settings, gives it $HostIp/24 and waits until the address is usable
    $ipif = Get-NetIPInterface -InterfaceIndex $a.ifIndex -AddressFamily IPv4
    $addrs = @(Get-NetIPAddress -InterfaceIndex $a.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue)
    $gw = @(Get-NetRoute -InterfaceIndex $a.ifIndex -DestinationPrefix "0.0.0.0/0" -ErrorAction SilentlyContinue)
    $dns = (Get-DnsClientServerAddress -InterfaceIndex $a.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue).ServerAddresses
    Remember "ip:$($a.InterfaceGuid)" ([pscustomobject]@{
        adapter = $a.Name; guid = "$($a.InterfaceGuid)"; dhcp = "$($ipif.Dhcp)"
        addresses = @($addrs | Where-Object { $_.IPAddress -notlike "169.254.*" -and $_.IPAddress -ne $HostIp } | ForEach-Object { "$($_.IPAddress)/$($_.PrefixLength)" })
        gateways = @($gw | ForEach-Object NextHop)
        dns = @($dns)
    })
    # netsh, not New-NetIPAddress: on an adapter without a link the latter changes only the
    # active store and fails on the persistent one ("Inconsistent parameters ... Dhcp Enabled")
    Clear-HostIp $a                 # a half-set address of an earlier run: "already exists" otherwise
    Set-StaticIp $a $HostIp "255.255.255.0" $null
    for ($i = 0; $i -lt 40; $i++) {
        $x = Get-NetIPAddress -InterfaceIndex $a.ifIndex -AddressFamily IPv4 -IPAddress $HostIp -ErrorAction SilentlyContinue
        if ($x -and "$($x.AddressState)" -eq "Preferred") { break }
        Start-Sleep -Milliseconds 250
    }
}

function Undo-DcaIp($a) {
    $key = "ip:$($a.InterfaceGuid)"
    $s = Load-State
    if ($s -and ($s.PSObject.Properties.Name -contains $key) -and (Restore-Ip $a $s.$key)) { Forget $key }
}

function Find-DcaAdapter {
    # the port the DCA1000 is wired to, found by asking the DCA1000 through each candidate:
    # wired, with a link, on no other network. Setting up tries them one by one and keeps the
    # address only where the DCA1000 answers.
    if ($Adapter) {
        $a = Get-NetAdapter -Name $Adapter -ErrorAction SilentlyContinue
        if (-not $a) { throw "No network adapter named '$Adapter' (Get-NetAdapter lists them)." }
        return $a
    }
    $wired = @(Get-WiredAdapters)
    if ($wired.Count -eq 0) {
        Fail "no wired Ethernet adapter found - plug in the Ethernet port or USB dongle the DCA1000 is wired to"
        return $null
    }
    foreach ($w in $wired | Where-Object { $_.Status -eq "Up" -and (Test-OtherNetwork $_) }) {
        Info "$($w.Name) ($($w.InterfaceDescription)): on another network (internet / LAN) - left alone"
    }
    $free = @($wired | Where-Object { -not (Test-OtherNetwork $_) })
    $cands = @($free | Where-Object Status -eq "Up" | Sort-Object { -not (Has-HostIp $_) })
    if ($cands.Count -eq 0) {
        if ($free.Count -eq 1) {
            Warn "no wired port has a link - $($free[0].Name) is the only one free, set up for when the DCA1000 is on"
            return $free[0]
        }
        Fail ("no wired port has a link to the DCA1000 (" + (($wired | ForEach-Object { "$($_.Name): $($_.Status)" }) -join ", ") +
              ") - the cable, the DCA1000's 5 V and its power switch")
        return $null
    }
    $asked = $false
    if (-not $CheckOnly -or (Get-NetFirewallRule -DisplayName $RuleName -ErrorAction SilentlyContinue)) {
        foreach ($c in $cands) {
            $had = Has-HostIp $c
            if (-not $had) {
                if ($CheckOnly) { continue }
                Release-Others $c
                try { Set-DcaIp $c } catch { Fail "$($c.Name): address not set: $($_.Exception.Message)"; continue }
            }
            $asked = $true
            $v = Test-Dca
            if ($v -eq "busy") {
                Warn "UDP $($Ports[0]) is held by another program (DARTscope's Measure tab, mmWave Studio?) - cannot ask the DCA1000; close it and run this again"
                if ($cands.Count -eq 1) { return $c }
                if (-not $had) { Undo-DcaIp $c }
                return $null
            }
            if ($v) {
                Ok "the DCA1000 answers on $($c.Name) ($($c.InterfaceDescription)), FPGA $v"
                return $c
            }
            Info "$($c.Name): no answer from the DCA1000 behind it"
            if (-not $had -and $cands.Count -gt 1) { Undo-DcaIp $c }
        }
    }
    if ($cands.Count -eq 1) {
        if ($asked) { Warn "the DCA1000 does not answer, $($cands[0].Name) is the only free wired port with a link - taken (5 V, power switch, SW1/SW2 as for mmWave Studio?)" }
        else { Info "$($cands[0].Name) is the only free wired port with a link - most likely the DCA1000's ('setup' asks it)" }
        return $cands[0]
    }
    $names = ($cands | ForEach-Object Name) -join ", "
    if (-not $asked) { Fail "more than one free wired port with a link ($names) - setting up asks the DCA1000 on each" }
    else { Fail "the DCA1000 answered on none of $names - power it, check its switches, or choose with -Adapter <name>" }
    return $null
}

function Show-Conflicts($ifIndex) {
    $others = Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Where-Object { $_.InterfaceIndex -ne $ifIndex -and $_.IPAddress -like "192.168.33.*" }
    foreach ($o in $others) {
        Fail "$($o.InterfaceAlias) also has $($o.IPAddress) in 192.168.33.0/24 - the DCA1000 traffic may leave through it; disconnect that network or change its address"
    }
}

function Setup-Lan {
    Section "LAN"
    Setup-Firewall              # first: the DCA1000's answer to the probe has to get in
    $a = Find-DcaAdapter
    if (-not $a) { return }
    $bus = Get-Bus $a
    Info "adapter: $($a.Name) - $($a.InterfaceDescription), $bus, $($a.Status), $($a.LinkSpeed)"
    if ($bus -eq "USB") {
        Info "a USB adapter: Windows keeps the address for this adapter only - after another dongle (or a new one) run this again"
    }
    if ($a.Status -ne "Up") {
        Warn "no link - the cable, the DCA1000's 5 V and its power switch (the address is set anyway)"
    } elseif ($a.LinkSpeed -notmatch "Gbps") {
        Warn ("link at $($a.LinkSpeed) - the DCA1000 needs 1 Gbps" +
              $(if ($bus -eq "USB") { " (a USB 2.0 socket or hub caps a dongle at 100 Mbps: use a USB 3 socket)" } else { " (the cable?)" }))
    }

    $ipif = Get-NetIPInterface -InterfaceIndex $a.ifIndex -AddressFamily IPv4
    $addrs = @(Get-NetIPAddress -InterfaceIndex $a.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue)
    $good = $addrs | Where-Object { $_.IPAddress -eq $HostIp -and $_.PrefixLength -eq 24 }
    $extra = $addrs | Where-Object { $_.IPAddress -ne $HostIp -and $_.IPAddress -notlike "169.254.*" }
    $gw = @(Get-NetRoute -InterfaceIndex $a.ifIndex -DestinationPrefix "0.0.0.0/0" -ErrorAction SilentlyContinue)

    if ($good -and $ipif.Dhcp -eq "Disabled" -and -not $extra -and -not $gw) {
        Ok "$HostIp/24, static, no gateway"
    } elseif ($CheckOnly) {
        Fail ("address is " + (($addrs | ForEach-Object { "$($_.IPAddress)/$($_.PrefixLength)" }) -join ", ") +
              ", DHCP $($ipif.Dhcp) - needs $HostIp/24 static")
    } else {
        try {
            Release-Others $a
            Set-DcaIp $a
            Done "$($a.Name): $HostIp/24, static, no gateway"
        } catch { Fail "$($a.Name): address not set: $($_.Exception.Message)" }
    }
    Release-Others $a
    Show-Conflicts $a.ifIndex
    Setup-AdapterTuning $a
}

function Get-IpEntries($s) {
    # "ip" from an older run of this script, "ip:<adapter guid>" now
    if (-not $s) { return @() }
    @($s.PSObject.Properties | Where-Object { $_.Name -match "^ip(:|$)" })
}

function Clear-HostIp($a) {
    foreach ($store in "ActiveStore", "PersistentStore") {
        Get-NetIPAddress -InterfaceIndex $a.ifIndex -AddressFamily IPv4 -IPAddress $HostIp -PolicyStore $store -ErrorAction SilentlyContinue |
            Remove-NetIPAddress -Confirm:$false -ErrorAction SilentlyContinue
    }
}

function Release-Others($a) {
    # every other adapter with the address gives it up first - Windows refuses one address on
    # two adapters ("The object already exists"), and two would break the route anyway. One this
    # script set up before (the built-in port, before the dongle came) gets its old settings back.
    if ($CheckOnly) { return }
    $s = Load-State
    $others = @(Get-NetAdapter -ErrorAction SilentlyContinue | Where-Object {
        "$($_.InterfaceGuid)" -ne "$($a.InterfaceGuid)" -and (Has-HostIp $_) -and -not (Test-OtherNetwork $_) })
    foreach ($o in $others) {
        $p = Get-IpEntries $s | Where-Object { $_.Value.guid -eq "$($o.InterfaceGuid)" } | Select-Object -First 1
        if ($p) {
            if (Restore-Ip $o $p.Value) { Forget $p.Name }
        } else {
            Clear-HostIp $o
            Done "$($o.Name): $HostIp removed"
        }
        Info "the address moves from $($o.Name) to $($a.Name)"
    }
}

function Restore-Ip($a, $e) {
    try {
        if ($e.dhcp -eq "Enabled" -or -not @($e.addresses).Count) {
            Clear-HostIp $a
            # netsh fails on an adapter whose DHCP is on already (a half-done earlier run)
            if ("$((Get-NetIPInterface -InterfaceIndex $a.ifIndex -AddressFamily IPv4).Dhcp)" -ne "Enabled") {
                Invoke-Netsh interface ipv4 set address "name=$($a.ifIndex)" source=dhcp
            }
            try { Invoke-Netsh interface ipv4 set dnsservers "name=$($a.ifIndex)" source=dhcp } catch { }
            Done "$($a.Name): DHCP again"
        } else {
            $first, $rest = @($e.addresses)
            $p = $first -split "/"
            Set-StaticIp $a $p[0] (Prefix-Mask ([int]$p[1])) (@($e.gateways) | Select-Object -First 1)
            foreach ($ip in @($rest)) {
                $q = $ip -split "/"
                Invoke-Netsh interface ipv4 add address "name=$($a.ifIndex)" "address=$($q[0])" "mask=$(Prefix-Mask ([int]$q[1]))"
            }
            if (@($e.dns).Count) { Set-DnsClientServerAddress -InterfaceIndex $a.ifIndex -ServerAddresses @($e.dns) }
            Done ("$($a.Name): static " + (@($e.addresses) -join ", ") + $(if (@($e.gateways).Count) { ", gateway " + (@($e.gateways) -join ", ") }))
        }
        return $true
    } catch {
        Fail "$($a.Name) address not restored: $($_.Exception.Message)"
        return $false
    }
}

function Invoke-Netsh {
    # netsh writes in the console's OEM code page (852 on Czech Windows)
    $enc = [Console]::OutputEncoding
    try {
        [Console]::OutputEncoding = [Text.Encoding]::GetEncoding([Globalization.CultureInfo]::CurrentCulture.TextInfo.OEMCodePage)
        $r = netsh @args | Out-String
    } finally { [Console]::OutputEncoding = $enc }
    if ($LASTEXITCODE -ne 0) { throw "netsh $($args -join ' '): $($r.Trim())" }
}

function Set-StaticIp($a, $ip, $mask, $gateway) {
    # replaces every IPv4 address and the gateway, in the active and the persistent store
    $cmd = @("interface", "ipv4", "set", "address", "name=$($a.ifIndex)", "source=static", "address=$ip", "mask=$mask")
    if ($gateway) { $cmd += "gateway=$gateway" } else { $cmd += "gateway=none" }
    Invoke-Netsh @cmd
}

function Prefix-Mask([int]$prefix) {
    $bits = ("1" * $prefix).PadRight(32, "0")
    return ((0..3 | ForEach-Object { [Convert]::ToInt32($bits.Substring($_ * 8, 8), 2) }) -join ".")
}

function Set-Advanced($a, $p, $displayValue) {
    Remember "adv:$($a.InterfaceGuid):$($p.RegistryKeyword)" ([pscustomobject]@{
        adapter = $a.Name; guid = "$($a.InterfaceGuid)"; keyword = $p.RegistryKeyword; value = @($p.RegistryValue)[0]; display = $p.DisplayValue })
    Set-NetAdapterAdvancedProperty -Name $a.Name -RegistryKeyword $p.RegistryKeyword -DisplayValue $displayValue
}

function Setup-AdapterTuning($a) {
    # power saving that drops the link or packets; names differ per driver (Realtek, Intel, ASIX...)
    $props = @(Get-NetAdapterAdvancedProperty -Name $a.Name -ErrorAction SilentlyContinue)
    foreach ($p in $props | Where-Object { $_.DisplayName -match "Energy.Efficient|Green Ethernet|Power Saving|Advanced EEE|Gigabit Lite|Idle Power" -or
                                           $_.RegistryKeyword -match "^\*?EEE$|GreenEthernet|PowerSavingMode|AdvancedEEE|GigaLite" }) {
        $off = $p.ValidDisplayValues | Where-Object { $_ -match "^(Disabled|Off|Vypnuto|Zak)" } | Select-Object -First 1
        if (-not $off) { continue }
        if ($p.DisplayValue -eq $off) { Ok "$($p.DisplayName): $off"; continue }
        if ($CheckOnly) { Warn "$($p.DisplayName) is $($p.DisplayValue) (better $off)"; continue }
        try { Set-Advanced $a $p $off; Done "$($p.DisplayName): $off" }
        catch { Warn "$($p.DisplayName) not changed: $($_.Exception.Message)" }
    }
    $rb = $props | Where-Object { $_.RegistryKeyword -eq "*ReceiveBuffers" } | Select-Object -First 1
    if ($rb) {
        $max = $rb.ValidDisplayValues | Where-Object { $_ -match "^\d+$" } | ForEach-Object { [int]$_ } | Measure-Object -Maximum
        $top = if ($max.Count) { [string]$max.Maximum } elseif ($rb.NumericParameterMaxValue) { [string]$rb.NumericParameterMaxValue } else { $null }
        if ($top) {
            if ($rb.DisplayValue -eq $top) { Ok "Receive Buffers: $top" }
            elseif ($CheckOnly) { Warn "Receive Buffers $($rb.DisplayValue) (better $top - fewer lost packets)" }
            else {
                try { Set-Advanced $a $rb $top; Done "Receive Buffers: $top" }
                catch { Warn "Receive Buffers not changed: $($_.Exception.Message)" }
            }
        }
    }
    # "Allow the computer to turn off this device" of Device Manager
    $pe = Get-PowerEnable $a
    if ($pe -and $pe.Enable) {
        if ($CheckOnly) { Warn "Windows may switch the adapter off to save power" }
        else {
            try {
                Remember "pm:$($a.InterfaceGuid)" ([pscustomobject]@{ adapter = $a.Name; guid = "$($a.InterfaceGuid)"; value = $true })
                $pe | Set-CimInstance -Property @{ Enable = $false }
                Done "Windows no longer switches the adapter off to save power"
            } catch { Warn "power management not changed: $($_.Exception.Message)" }
        }
    }
    # a USB dongle's own selective suspend
    $pm = Get-NetAdapterPowerManagement -Name $a.Name -ErrorAction SilentlyContinue
    if ($pm -and "$($pm.SelectiveSuspend)" -eq "Enabled") {
        if ($CheckOnly) { Warn "the adapter's USB selective suspend is on" }
        else {
            try {
                Remember "ss:$($a.InterfaceGuid)" ([pscustomobject]@{ adapter = $a.Name; guid = "$($a.InterfaceGuid)"; value = "Enabled" })
                Set-NetAdapterPowerManagement -Name $a.Name -SelectiveSuspend Disabled -NoRestart
                Done "the adapter's USB selective suspend off"
            } catch { Warn "the adapter's selective suspend not changed: $($_.Exception.Message)" }
        }
    }
}

function Get-PowerEnable($a) {
    Get-CimInstance -Namespace root\wmi -ClassName MSPower_DeviceEnable -ErrorAction SilentlyContinue |
        Where-Object { $_.InstanceName.StartsWith($a.PnPDeviceID, [StringComparison]::OrdinalIgnoreCase) } | Select-Object -First 1
}

function Setup-Firewall {
    $rule = Get-NetFirewallRule -DisplayName $RuleName -ErrorAction SilentlyContinue
    if ($rule -and $rule.Enabled -eq "True") { Ok "firewall: inbound UDP $($Ports -join ', ') from $DcaIp allowed" }
    elseif ($CheckOnly) { Fail "firewall: no allow rule for inbound UDP $($Ports -join ', ') (Windows asks or blocks per program)" }
    else {
        Remember "rule" ([bool]$rule)
        if ($rule) { $rule | Remove-NetFirewallRule }
        New-NetFirewallRule -DisplayName $RuleName -Description "DARTscope: DCA1000EVM config and data ports" `
            -Direction Inbound -Protocol UDP -LocalPort $Ports -RemoteAddress $DcaIp -Action Allow -Profile Any | Out-Null
        Done "firewall: inbound UDP $($Ports -join ', ') from $DcaIp allowed"
    }

    # a block rule wins over any allow rule: the ones Windows made when its prompt was cancelled
    $blocks = @(Get-NetFirewallApplicationFilter -ErrorAction SilentlyContinue |
        Where-Object { $_.Program -and $_.Program -ne "Any" -and $Programs -contains [IO.Path]::GetFileNameWithoutExtension($_.Program) } |
        Get-NetFirewallRule -ErrorAction SilentlyContinue |
        Where-Object { $_.Direction -eq "Inbound" -and $_.Action -eq "Block" -and $_.Enabled -eq "True" })
    if (-not $blocks) { Ok "firewall: no block rule for python / DARTscope / mmWave Studio"; return }
    foreach ($b in $blocks) {
        $app = ($b | Get-NetFirewallApplicationFilter).Program
        if ($CheckOnly) { Fail "firewall block rule '$($b.DisplayName)' for $app"; continue }
        Remember "block:$($b.Name)" $true
        $b | Disable-NetFirewallRule
        Done "firewall block rule '$($b.DisplayName)' for $app switched off"
    }
}

# --- USB -------------------------------------------------------------------------------------

function Find-Inf($names, $id) {
    # mmWave Studio's ftdi folder first: other FTDI drivers under C:\ti lack TI's 0451:FD03
    $roots = @(Get-ChildItem "C:\ti\mmwave_studio_*\ftdi" -Directory -ErrorAction SilentlyContinue | ForEach-Object FullName) +
             @("C:\ti", "${env:ProgramFiles}\Texas Instruments", "${env:ProgramFiles(x86)}\Texas Instruments") | Where-Object { Test-Path $_ }
    $pid4 = ($id -split "PID_")[1]
    foreach ($n in $names) {
        foreach ($r in $roots) {
            $hit = Get-ChildItem $r -Recurse -Filter $n -ErrorAction SilentlyContinue |
                Where-Object { $n -notmatch "^ftdi" -or (Select-String -Path $_.FullName -Pattern "PID_$pid4" -Quiet) } |
                Select-Object -First 1
            if ($hit) { $hit; break }
        }
    }
}

function Test-DriverInStore($infName) {
    $out = pnputil /enum-drivers | Out-String
    return $out -match [regex]::Escape($infName)
}

function Get-UsbSuspend {
    # the output is in the language of Windows: the current AC and DC indices are its last two hex numbers
    $hex = @([regex]::Matches((powercfg /query SCHEME_CURRENT $UsbSubgroup $UsbSuspend | Out-String), "0x([0-9a-fA-F]{8})") |
             ForEach-Object { [Convert]::ToInt32($_.Groups[1].Value, 16) })
    if ($hex.Count -lt 2) { return $null }
    return [pscustomobject]@{ ac = $hex[-2]; dc = $hex[-1] }
}

function Set-UsbSuspend($ac, $dc) {
    powercfg /setacvalueindex SCHEME_CURRENT $UsbSubgroup $UsbSuspend $ac
    powercfg /setdcvalueindex SCHEME_CURRENT $UsbSubgroup $UsbSuspend $dc
    powercfg /setactive SCHEME_CURRENT
}

function Setup-Usb {
    Section "USB"
    foreach ($d in $Devices) {
        $present = @(Get-PnpDevice -PresentOnly -ErrorAction SilentlyContinue | Where-Object { $_.InstanceId -match [regex]::Escape($d.Id) })
        $inStore = $d.Inf | Where-Object { Test-DriverInStore $_ }
        if ($present) {
            $bad = @($present | Where-Object { $_.Status -ne "OK" })
            if (-not $bad) {
                $ports = ($present | Where-Object Class -eq "Ports" | ForEach-Object { if ($_.FriendlyName -match "\((COM\d+)\)") { $matches[1] } }) -join ", "
                Ok "$($d.Name): plugged in, driver OK$(if ($ports) { " ($ports)" })"
                continue
            }
            Warn "$($d.Name): plugged in, $($bad.Count) function(s) without a working driver"
        } elseif ($inStore) {
            Ok "$($d.Name): not plugged in, driver installed"
            continue
        } elseif (-not $d.Need) {
            Info "$($d.Name): not plugged in, no driver (only needed with that board)"
            continue
        } else {
            Warn "$($d.Name): not plugged in and no driver installed"
        }

        $infs = @(Find-Inf $d.Inf $d.Id)
        if (-not $infs) {
            if ($d.Id -match "10C4") {
                Fail "$($d.Name): no driver - install Silicon Labs 'CP210x Universal Windows Driver' (silabs.com) or let Windows Update find it"
            } else {
                Fail "$($d.Name): no driver and none found under C:\ti - install mmWave Studio 2.1.1 (DCA1000) or UniFlash / CCS (XDS110)"
            }
            continue
        }
        if ($CheckOnly) { Fail "$($d.Name): driver to install from $($infs[0].DirectoryName)"; continue }
        foreach ($inf in $infs) {
            $r = pnputil /add-driver "$($inf.FullName)" /install | Out-String
            if ($LASTEXITCODE -eq 0 -or $r -match "Added driver packages:\s+[1-9]|already exists") { Done "driver $($inf.Name) from $($inf.DirectoryName)" }
            else { Fail "driver $($inf.Name): pnputil said: $($r.Trim())" }
        }
        pnputil /scan-devices | Out-Null
    }

    $s = Get-UsbSuspend
    if (-not $s) { Info "USB selective suspend: not offered by this power plan" }
    elseif ($s.ac -eq 0 -and $s.dc -eq 0) { Ok "USB selective suspend off" }
    elseif ($CheckOnly) { Warn "USB selective suspend on - Windows may suspend the FTDI / radar UART" }
    else {
        Remember "usbSuspend" $s
        Set-UsbSuspend 0 0
        Done "USB selective suspend off (AC and battery)"
    }
}

# --- check -----------------------------------------------------------------------------------

function Check-All {
    Section "Programs"
    $busy = Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.ProcessName -match "^(mmWaveStudio|DCA1000EVM_CLI_Record|DCA1000EVM_CLI_Control)$" }
    if ($busy) { Warn ("running: " + (($busy | ForEach-Object ProcessName | Select-Object -Unique) -join ", ") + " - it holds the DCA1000's USB / UDP ports; close it before recording with DARTscope") }
    else { Ok "mmWave Studio and the DCA1000 CLI are not running" }

    Section "DCA1000 (python -m acquisition check)"
    $py = Get-Command python -ErrorAction SilentlyContinue
    # acquisition\__main__.py, not the folder: DARTscope.exe unpacks only radarlink_host.py there, and
    # python on the PATH then failed with "No module named acquisition.__main__"
    if (-not $py -or -not (Test-Path (Join-Path $RepoRoot "acquisition\__main__.py"))) { Info "skipped (no python on PATH or not in the DARTscope folder)"; return }
    Push-Location $RepoRoot
    $ErrorActionPreference = "Continue"            # python's stderr is output here, not an error
    try {
        $out = & $py.Source -m acquisition check 2>&1
        $out | ForEach-Object { Write-Host "  $_" }
        if ($LASTEXITCODE -ne 0) { $script:Problems.Add("python -m acquisition check reported a FAIL") }
    } finally { Pop-Location }
}

# --- revert ----------------------------------------------------------------------------------

function Find-Saved($entry) {
    $a = Get-NetAdapter -ErrorAction SilentlyContinue | Where-Object { "$($_.InterfaceGuid)" -eq $entry.guid } | Select-Object -First 1
    if (-not $a) { $a = Get-NetAdapter -Name $entry.adapter -ErrorAction SilentlyContinue }
    if (-not $a) { Warn "adapter $($entry.adapter) is not here (a dongle unplugged?) - plug it in and revert again"; $script:Problems.Add("adapter missing") }
    return $a
}

function Revert-Setup {
    Section "Revert"
    $s = Load-State
    if (-not $s) { Info "nothing to revert ($StateFile does not exist - nothing was set up, or it was reverted)"; return }
    Info "back to the settings from before $($s.created)"
    $names = $s.PSObject.Properties.Name
    if ($CheckOnly) {
        foreach ($n in $names | Where-Object { $_ -notin "os", "created" }) { Info "would restore $n" }
        return
    }

    if ($names -contains "rule") {
        Get-NetFirewallRule -DisplayName $RuleName -ErrorAction SilentlyContinue | Remove-NetFirewallRule
        Done "firewall rule '$RuleName' removed"
    }
    foreach ($n in $names | Where-Object { $_ -like "block:*" }) {
        $id = $n.Substring(6)
        try { Enable-NetFirewallRule -Name $id; Done "firewall block rule $id on again" } catch { Warn "block rule ${id}: $($_.Exception.Message)" }
    }
    foreach ($n in $names | Where-Object { $_ -like "adv:*" }) {
        $e = $s.$n; $a = Find-Saved $e
        if (-not $a) { continue }
        $kw = if ($e.keyword) { $e.keyword } else { $n.Substring(4) }          # "adv:<kw>" of an older run
        try {
            Set-NetAdapterAdvancedProperty -Name $a.Name -RegistryKeyword $kw -RegistryValue $e.value
            Done "$($a.Name) ${kw}: $($e.display)"
        } catch { Warn "$kw not restored: $($_.Exception.Message)" }
    }
    foreach ($n in $names | Where-Object { $_ -match "^pm(:|$)" }) {
        $a = Find-Saved $s.$n
        if ($a) {
            try { Get-PowerEnable $a | Set-CimInstance -Property @{ Enable = $true }; Done "$($a.Name): Windows may switch it off to save power again" }
            catch { Warn "power management not restored: $($_.Exception.Message)" }
        }
    }
    foreach ($n in $names | Where-Object { $_ -match "^ss(:|$)" }) {
        $a = Find-Saved $s.$n
        if ($a) {
            try { Set-NetAdapterPowerManagement -Name $a.Name -SelectiveSuspend Enabled -NoRestart; Done "$($a.Name): USB selective suspend on again" }
            catch { Warn "selective suspend not restored: $($_.Exception.Message)" }
        }
    }
    if ($names -contains "usbSuspend") {
        Set-UsbSuspend $s.usbSuspend.ac $s.usbSuspend.dc
        Done "USB selective suspend as before (AC $($s.usbSuspend.ac), battery $($s.usbSuspend.dc))"
    }
    foreach ($p in Get-IpEntries $s) {
        $a = Find-Saved $p.Value
        if ($a) { [void](Restore-Ip $a $p.Value) }
    }
    Info "installed drivers stay (mmWave Studio uses them too)"
    if ($script:Problems.Count -eq 0) { Remove-Item $StateFile }
    else { Warn "$StateFile kept - revert again once the adapter is back" }
}

# --- main ------------------------------------------------------------------------------------

Write-Host "DARTscope - DCA1000 set-up ($(if ($CheckOnly) { 'check only' } elseif ($Revert) { 'revert' } else { 'set up' }))"
if ($Revert) { Revert-Setup; Finish ([int]($script:Problems.Count -gt 0)) }
Setup-Lan
Setup-Usb
Check-All

Section "Result"
if ($script:Problems.Count -eq 0) {
    Write-Host "  Everything is ready for the DCA1000." -ForegroundColor Green
    Finish 0
}
foreach ($p in $script:Problems) { Write-Host "  - $p" -ForegroundColor Red }
if ($CheckOnly) { Write-Host "  Run without -CheckOnly to set up what can be set up." }
Write-Host "  -Revert puts back what this script changed."
Finish 1
