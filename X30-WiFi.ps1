param(
    [ValidateSet('Menu','Inspect','Apply','Restore')][string]$Action = 'Menu',
    [guid]$ExpectedGuid = [guid]::Empty,
    [string]$ExpectedHash = ''
)

$ErrorActionPreference = 'Stop'
$configPath = Join-Path $PSScriptRoot 'x30.local.json'
$netshPath = Join-Path $env:SystemRoot 'System32\netsh.exe'

function Read-X30Settings {
    if (-not (Test-Path -LiteralPath $configPath -PathType Leaf)) {
        throw '请先在项目根目录创建 x30.local.json，填写 adapter、ssid、pc_ip。'
    }
    try {
        $raw = Get-Content -LiteralPath $configPath -Raw -Encoding UTF8
        $cfg = $raw | ConvertFrom-Json
    } catch { throw '无法读取 x30.local.json，请检查 UTF-8 编码和 JSON 格式。' }
    $fields = @('adapter','ssid','pc_ip')
    if ($raw -notmatch '^\s*\{' -or $cfg -isnot [pscustomobject] -or
        @($cfg.PSObject.Properties).Count -ne $fields.Count) {
        throw '配置文件只允许 adapter、ssid、pc_ip 三个字段，勿保存密码。'
    }
    foreach ($field in $fields) {
        if ($cfg.PSObject.Properties.Name -cnotcontains $field) { throw "配置文件缺少 $field 字段。" }
        $value = $cfg.$field
        if ($value -isnot [string] -or -not $value.Trim() -or $value.Trim() -cne $value -or
            $value -match '[\p{Cc}\p{Cf}\p{Co}\p{Cn}]|[^\S ]') {
            throw "请检查 x30.local.json 中的 $field 字段。"
        }
    }
    if (($cfg.adapter -replace '[\uD800-\uDBFF][\uDC00-\uDFFF]', 'x').Length -gt 128 -or
        $cfg.adapter -match '[*?\[\]]') {
        throw '网卡名不得超过 128 个字符或包含通配符。'
    }
    if ([Text.Encoding]::UTF8.GetByteCount($cfg.ssid) -gt 32 -or $cfg.ssid -ceq 'X30_EXAMPLE_5G') {
        throw '请填写不超过 32 字节的真实机器人热点名称，不能使用示例值。'
    }
    if ($cfg.pc_ip -notmatch '^192\.168\.1\.([1-9][0-9]{0,2})$' -or
        [int]$Matches[1] -gt 254 -or [int]$Matches[1] -in 1,103,105,106) {
        throw '请使用未占用的 192.168.1.x 主机地址，避开网关 .1 和机器人 .103、.105、.106。'
    }
    return $cfg
}

function Get-X30Adapter {
    # Exact alias, physical 802.11 and a USB device ID. Never choose the first Wi-Fi radio.
    $matchesUsb = @(Get-NetAdapter -Physical | Where-Object {
        $_.Name -eq $aliasName -and $_.InterfaceType -eq 71
    })
    if ($matchesUsb.Count -ne 1) { throw "找不到指定的物理无线网卡 $aliasName，请核对 adapter。" }
    $dev = $matchesUsb[0]
    $id = $dev.PnPDeviceID
    if (-not $id) {
        $id = (Get-CimInstance Win32_NetworkAdapter -Filter "InterfaceIndex = $([int]$dev.ifIndex)").PNPDeviceID
    }
    if ($id -notmatch '^USB\\' -or -not $dev.InterfaceGuid -or [int]$dev.ifIndex -le 0) {
        throw "无法确认 $aliasName 是 USB 无线网卡，停止操作。"
    }
    if ($ExpectedGuid -ne [guid]::Empty -and [guid]$dev.InterfaceGuid -ne $ExpectedGuid) {
        throw '管理员授权期间网卡已改变，请重新打开助手。'
    }
    return $dev
}

function Test-X30Ssid([guid]$guid) {
    # Bind each SSID to the WLAN interface GUID. A saved profile name can differ from the actual SSID.
    $onTarget = $false
    $lines = & $netshPath wlan show interfaces
    if ($LASTEXITCODE -ne 0) { return $false }
    foreach ($line in $lines) {
        if ($line -match '^\s*GUID\s*[:：]\s*\{?([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})\}?\s*$') {
            $onTarget = ([guid]$Matches[1] -eq $guid)
        } elseif ($onTarget -and $line -match '^\s*SSID\s*[:：]\s*(.+?)\s*$') {
            return [string]::Equals($Matches[1], $hotspot, [StringComparison]::Ordinal)
        }
    }
    return $false
}

function Get-X30RadioState {
    $dev = Get-X30Adapter
    $idx = [int]$dev.ifIndex
    $guid = [guid]$dev.InterfaceGuid
    $v4 = Get-NetIPInterface -InterfaceIndex $idx -AddressFamily IPv4
    $ips = @(Get-NetIPAddress -AddressFamily IPv4 | Where-Object InterfaceIndex -eq $idx)
    $defaults = @(Get-NetRoute -AddressFamily IPv4 | Where-Object {
        $_.InterfaceIndex -eq $idx -and $_.DestinationPrefix -eq '0.0.0.0/0'
    })
    $regPath = 'HKLM:\SYSTEM\CurrentControlSet\Services\Tcpip\Parameters\Interfaces\' + $guid.ToString('B')
    $dns = (Get-ItemProperty -LiteralPath $regPath).NameServer
    $manual = @($ips | Where-Object PrefixOrigin -eq 'Manual')
    $owned = ($manual.Count -eq 1 -and $manual[0].IPAddress -eq $targetAddress -and
              $manual[0].PrefixLength -eq 24 -and $defaults.Count -eq 0 -and $v4.Dhcp -eq 'Disabled')
    [pscustomobject]@{
        Index=$idx; Guid=$guid; OnRobot=($dev.Status -eq 'Up' -and (Test-X30Ssid $guid))
        Auto=($v4.Dhcp -eq 'Enabled'); ManualDNS=([bool]$dns); Owned=$owned
        Preferred=($owned -and $manual[0].AddressState -eq 'Preferred')
        Addresses=$ips; ManualCount=$manual.Count; DAD=$v4.DadTransmits
        Gateway=@($defaults | ForEach-Object { $_.NextHop })
    }
}

function Show-X30RadioState($state) {
    $addr = @($state.Addresses | ForEach-Object { "$($_.IPAddress)/$($_.PrefixLength) [$($_.AddressState)]" }) -join ', '
    $gw = $state.Gateway -join ', '
    if (-not $addr) { $addr = '无' }
    if (-not $gw) { $gw = '无' }
    Write-Host "X30 双网卡助手    |    $aliasName" -ForegroundColor Cyan
    if ($state.OnRobot) { Write-Host "已连接 $hotspot" -ForegroundColor Green }
    else { Write-Host "未确认连接 $hotspot。请核对热点及 Windows 的 WLAN 位置访问权限。" -ForegroundColor Yellow }
    Write-Host "IPv4  $addr    网关  $gw"
}

function Test-X30Overlap([int]$idx) {
    # Also catch wider and narrower on-link networks intersecting 192.168.1.0/24.
    $routes = Get-NetRoute -AddressFamily IPv4 -PolicyStore ActiveStore
    foreach ($r in $routes) {
        if ($r.InterfaceIndex -eq $idx -or $r.NextHop -ne '0.0.0.0') { continue }
        $prefix, $bits = $r.DestinationPrefix -split '/'
        if ([int]$bits -eq 0) { continue }
        $width = [Math]::Min([int]$bits, 24)
        $bytes = ([ipaddress]$prefix).GetAddressBytes()
        $net = ([int]$bytes[0] -shl 16) -bor ([int]$bytes[1] -shl 8) -bor [int]$bytes[2]
        if (($net -shr (24 - $width)) -eq (0xC0A801 -shr (24 - $width))) { return $true }
    }
    return $false
}

function Get-X30Conflict($state) {
    $taken = Get-NetIPAddress -AddressFamily IPv4 | Where-Object {
        $_.IPAddress -eq $targetAddress -and
            ($_.InterfaceIndex -ne $state.Index -or -not $state.Owned -or $_.AddressState -eq 'Duplicate')
    }
    if ($taken) { return 13 }
    if (Test-X30Overlap $state.Index) { return 14 }
    return 0
}

function Set-X30AddressMode($state, [bool]$automatic) {
    $current = Get-X30RadioState
    if ($current.Guid -ne $state.Guid -or $current.Index -ne $state.Index -or $current.ManualDNS) {
        throw '网卡或 DNS 设置发生变化。'
    }
    $arguments = @('interface','ipv4','set','address',"name=$($current.Index)")
    if ($automatic) {
        if ($current.Auto) { return }
        if (-not $current.Owned) { throw '当前静态地址不属于本次配置，未修改。' }
        $arguments += 'source=dhcp'
    } else {
        if (-not $current.OnRobot -or -not $current.Auto -or $current.ManualCount -gt 0 -or
            $current.DAD -lt 1 -or (Get-X30Conflict $current)) { throw '网络状态已改变。' }
        $arguments += @('source=static',"address=$targetAddress",'mask=255.255.255.0','gateway=none')
    }
    $arguments += 'store=persistent'
    $null = & $netshPath @arguments
    if ($LASTEXITCODE -ne 0) { throw 'Windows 未接受 IPv4 设置。' }
}

function Invoke-X30Change([string]$mode) {
    $state = Get-X30RadioState
    if ($state.ManualDNS) { return 11 }
    if ($mode -eq 'Restore') {
        if ($state.Auto) { return 0 }
        if (-not $state.Owned) { return 11 }
        Set-X30AddressMode $state $true
        if ((Get-X30RadioState).Auto) { return 0 }
        return 18
    }
    if ($mode -ne 'Apply' -or -not $state.OnRobot) { return 12 }
    $conflict = Get-X30Conflict $state
    if ($conflict) { return $conflict }
    if ($state.Preferred) { return 0 }
    if (-not $state.Auto -or $state.ManualCount -gt 0 -or $state.DAD -lt 1) { return 11 }
    $reason = 15
    try {
        Set-X30AddressMode $state $false
        for ($attempt = 0; $attempt -lt 15; $attempt++) {
            Start-Sleep -Milliseconds 800
            $addr = Get-NetIPAddress -InterfaceIndex $state.Index -IPAddress $targetAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue
            if ($addr.AddressState -eq 'Duplicate') { $reason = 16; break }
            if ($addr.AddressState -eq 'Preferred') {
                $after = Get-X30RadioState
                if ($after.Preferred -and $after.OnRobot -and $after.Guid -eq $state.Guid -and
                    -not (Get-X30Conflict $after)) { return 0 }
                break
            }
        }
    } catch { $reason = 15 }
    try {
        Set-X30AddressMode $state $true
        if (-not (Get-X30RadioState).Auto) { return 18 }
    } catch { return 18 }
    return $reason
}

function Request-X30Change([string]$mode, $state) {
    $argsText = '-NoProfile -NonInteractive -File "' + $PSCommandPath + '" -Action ' + $mode +
                ' -ExpectedGuid ' + $state.Guid.ToString('D') + ' -ExpectedHash ' + $configHash
    $proc = Start-Process -FilePath (Join-Path $PSHOME 'powershell.exe') -ArgumentList $argsText -Verb RunAs -WindowStyle Hidden -PassThru -Wait
    switch ($proc.ExitCode) {
        0  { return }
        11 { throw '存在其他手动设置，或地址冲突检测未启用。请核对网卡设置。' }
        12 { throw "请先用 $aliasName 连上 $hotspot。" }
        13 { throw "本机已有网卡占用 $targetAddress，未修改。" }
        14 { throw '其他网卡也在使用与 192.168.1.0/24 重叠的直连网络，未修改。' }
        15 { throw "设置未生效，$aliasName 当前为自动获取 IP。" }
        16 { throw "Windows 检测到地址冲突，已恢复 $aliasName 自动获取 IP。" }
        18 { throw "未确认恢复成功。请用 ncpa.cpl 检查 $aliasName 的 IPv4 自动获取设置。" }
        default { throw "没有完成设置。请核对本机配置、网卡和管理员授权，退出码 $($proc.ExitCode)。" }
    }
}

function Start-X30Menu {
    $state = Get-X30RadioState
    Show-X30RadioState $state
    Write-Host ''
    Write-Host "  1   配置 $aliasName 为 $targetAddress/24，无默认网关，然后只读查询电量与姿态"
    Write-Host '  2   仅检查直连路径并查询电量与姿态，不改网络'
    Write-Host "  3   只将 $aliasName 的指定静态地址恢复为 DHCP"
    Write-Host '  0   退出'
    Write-Host '请选择未占用的地址。静态设置在重启或切换热点后仍保留，恢复时选 3。' -ForegroundColor Yellow
    $choice = Read-Host '输入选项并回车'
    if ($choice -eq '3') {
        if (-not $state.Auto) { Request-X30Change 'Restore' $state }
        Write-Host "$aliasName 已启用 DHCP，获取地址可能需要几秒。" -ForegroundColor Green
        return
    }
    if ($choice -notin @('1','2')) { return }
    $now = Get-X30RadioState
    if ($now.Guid -ne $state.Guid -or -not $now.OnRobot) { throw "请确认 $aliasName 已连接 $hotspot。" }
    switch (Get-X30Conflict $now) {
        13 { throw "本机已有网卡占用 $targetAddress。" }
        14 { throw '另一网卡的直连网段与 192.168.1.0/24 重叠。请先解决冲突。' }
    }
    if ($choice -eq '1' -and -not $now.Preferred) {
        Write-Host '请确认 Windows 管理员提示，等待系统检查地址是否冲突。'
        Request-X30Change 'Apply' $now
        Write-Host '已配置静态地址。即使查询超时，地址也会保留，选 3 可恢复。'
    }
    $guide = Join-Path $PSScriptRoot 'guide_log.py'
    $python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
        $python = (Get-Command python.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1).Source
        if (-not $python) { throw '未找到 Python，请先按项目说明创建 .venv。' }
    }
    & $python -B -X utf8 $guide --usb
    if ($LASTEXITCODE -ne 0) { Write-Host '本次未读到有效状态，请查看上面的检测结果。' -ForegroundColor Yellow }
}

try {
    $cfg = Read-X30Settings
    $configHash = (Get-FileHash -LiteralPath $configPath -Algorithm SHA256).Hash
    $aliasName, $hotspot, $targetAddress = $cfg.adapter, $cfg.ssid, $cfg.pc_ip
    if ($Action -in @('Apply','Restore')) {
        if ($ExpectedGuid -eq [guid]::Empty -or $configHash -ne $ExpectedHash) { throw '请通过菜单重新确认网卡和配置。' }
        exit (Invoke-X30Change $Action)
    }
    if ($Action -eq 'Inspect') { Show-X30RadioState (Get-X30RadioState); exit 0 }
    Start-X30Menu
} catch {
    Write-Host $_.Exception.Message -ForegroundColor Red
    exit 1
}
