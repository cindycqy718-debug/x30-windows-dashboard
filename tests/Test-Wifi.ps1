# Offline checks for Windows PowerShell 5.1 and PowerShell 7. No Pester required.
$ErrorActionPreference = 'Stop'
$file = Join-Path (Split-Path -Parent $PSScriptRoot) 'X30-WiFi.ps1'
$errorsFound = $null
$tree = [System.Management.Automation.Language.Parser]::ParseFile($file, [ref]$null, [ref]$errorsFound)
if ($errorsFound) { throw ($errorsFound | Out-String) }

# Import only these definitions. Never run the menu, UAC, real writer or main block.
$names = @('Read-X30Settings','Get-X30Adapter','Test-X30Ssid','Get-X30RadioState',
           'Test-X30Overlap','Get-X30Conflict','Invoke-X30Change')
$definitions = $tree.EndBlock.Statements | Where-Object {
    $_ -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $_.Name -in $names
}
if (@($definitions).Count -ne $names.Count) { throw 'Missing Wi-Fi helper function' }
foreach ($definition in $definitions) { . ([scriptblock]::Create($definition.Extent.Text)) }

$checks = 0
function Assert-X30Test([bool]$condition, [string]$label) {
    if (-not $condition) { throw "FAIL: $label" }
    $script:checks++
}
function Assert-X30Rejection([scriptblock]$operation, [string]$label) {
    $rejected = $false
    try { $null = & $operation } catch { $rejected = $true }
    Assert-X30Test $rejected $label
}

# All external input is synthetic, including file reads, registry and WLAN output.
$configPath = 'in-memory'
$netshPath = 'Get-X30MockWlan'
$aliasName = 'Wi-Fi 2'
$hotspot = '实验室-X30'
$targetAddress = '192.168.1.161'
$ExpectedGuid = [guid]::Empty
$guidUsb = [guid]'12340000-0000-0000-0000-000000000000'
$guidOther = [guid]'12340000-1111-1111-1111-111111111111'
$adapter = [pscustomobject]@{
    Name=$aliasName; InterfaceType=71; ifIndex=17; PnPDeviceID='USB\VID_TEST'
    InterfaceGuid=$guidUsb; Status='Up'
}
$other = [pscustomobject]@{
    Name='Wi-Fi'; InterfaceType=71; ifIndex=9; PnPDeviceID='PCI\VID_TEST'
    InterfaceGuid=$guidOther; Status='Up'
}
$address = [pscustomobject]@{
    InterfaceIndex=17; IPAddress=$targetAddress; PrefixOrigin='Manual'
    PrefixLength=24; AddressState='Preferred'
}
$addresses = @($address)
$ipv4 = [pscustomobject]@{ Dhcp='Disabled'; DadTransmits=3 }
$route = [pscustomobject]@{ InterfaceIndex=9; NextHop='0.0.0.0'; DestinationPrefix='10.0.0.0/8' }
$actualSsid = $hotspot
$dns = ''
$changes = @()
function Test-Path { return $true }
function Get-Content { return $script:json }
function Get-NetAdapter { $script:other; $script:adapter }
function Get-CimInstance { throw 'Unexpected CIM fallback' }
function Get-NetIPInterface { $script:ipv4 }
function Get-NetIPAddress { $script:addresses }
function Get-NetRoute { $script:route }
function Get-ItemProperty { [pscustomobject]@{ NameServer=$script:dns } }
function Start-Sleep {}
function Get-X30MockWlan {
    if (($args -join ' ') -ne 'wlan show interfaces') { throw 'Unexpected WLAN command' }
    $script:LASTEXITCODE = 0
    "GUID : {$guidUsb}"
    if ($actualSsid) { "SSID : $actualSsid" }
    "GUID : $guidOther"
    "SSID : $hotspot"
}
function Set-X30AddressMode($state, [bool]$automatic) {
    if ($state.Index -ne 17 -or $state.Guid -ne $guidUsb) { throw 'Wrong adapter' }
    $script:changes += $automatic
    if ($automatic) {
        $script:addresses = @()
        $script:ipv4.Dhcp = 'Enabled'
    } else {
        # Simulate Windows detecting a duplicate after the static address was set.
        $script:address.AddressState = 'Duplicate'
        $script:addresses = @($script:address)
        $script:ipv4.Dhcp = 'Disabled'
    }
}

$valid = @{adapter=$aliasName; ssid=$hotspot; pc_ip=$targetAddress}
$json = $valid | ConvertTo-Json -Compress
Assert-X30Test ((Read-X30Settings).ssid -ceq $hotspot) 'valid UTF-8 SSID'
foreach ($invalid in @("[$json]",'{}','{"adapter":"a","ssid":"b"}',
    '{"adapter":"a","ssid":"b","pc_ip":"192.168.1.90","extra":false}',
    '{"Adapter":"a","ssid":"b","pc_ip":"192.168.1.90"}')) {
    $json = $invalid
    Assert-X30Rejection { Read-X30Settings } 'exact three-field JSON object'
}
$cases = @{
    adapter=@('Wi*','Wi?','[ab]','Wi]',' Wi-Fi','',('a' * 129),42)
    ssid=@('X30_EXAMPLE_5G',('测' * 11),("test" + [char]0x200B),("A" + [char]10 + "B"))
    pc_ip=@('192.168.1.0','192.168.1.1','192.168.1.103','192.168.1.105','192.168.1.106',
            '192.168.1.255','192.168.1.02','192.168.0.2','192.168.1.2/24')
}
foreach ($field in $cases.Keys) {
    foreach ($bad in $cases[$field]) {
        $cfg = $valid.Clone()
        $cfg[$field] = $bad
        $json = $cfg | ConvertTo-Json -Compress
        Assert-X30Rejection { Read-X30Settings } "invalid $field"
    }
}

Assert-X30Test ((Get-X30Adapter).ifIndex -eq 17) 'select physical USB by alias'
$adapter.PnPDeviceID = 'PCI\VID_TEST'
Assert-X30Rejection { Get-X30Adapter } 'reject non-USB'
$adapter.PnPDeviceID = 'USB\VID_TEST'
$adapter.InterfaceType = 6
Assert-X30Rejection { Get-X30Adapter } 'reject wired USB'
$adapter.InterfaceType = 71
$ExpectedGuid = $guidOther
Assert-X30Rejection { Get-X30Adapter } 'reject changed GUID'
$ExpectedGuid = [guid]::Empty
foreach ($actualSsid in @('实验室-x30','','another')) {
    Assert-X30Test ((Invoke-X30Change Apply) -eq 12) 'wrong or absent SSID despite match on other radio'
}
$actualSsid = $hotspot
$state = Get-X30RadioState
Assert-X30Test ($state.OnRobot -and $state.Preferred -and $state.Owned) 'existing manual address'
Assert-X30Test ((Get-X30Conflict $state) -eq 0) 'own address is not a conflict'
Assert-X30Test ((Invoke-X30Change Apply) -eq 0) 'already configured is a no-op'
$dns = '192.0.2.1'
Assert-X30Test ((Invoke-X30Change Restore) -eq 11) 'leave manual DNS untouched'
$dns = ''
$address.PrefixLength = 16
Assert-X30Test ((Invoke-X30Change Restore) -eq 11) 'leave unrelated static configuration untouched'
$address.PrefixLength = 24
$address.AddressState = 'Duplicate'
Assert-X30Test ((Invoke-X30Change Apply) -eq 13) 'reject duplicate flagged by Windows'
$address.AddressState = 'Preferred'
$addresses += [pscustomobject]@{InterfaceIndex=9; IPAddress=$targetAddress; AddressState='Preferred'}
Assert-X30Test ((Invoke-X30Change Apply) -eq 13) 'reject duplicate on other interface'
$addresses = @($address)
foreach ($prefix in '192.168.1.0/24','192.168.1.128/25','192.168.1.103/32','192.168.0.0/16','192.0.0.0/8') {
    $route.DestinationPrefix = $prefix
    Assert-X30Test ((Invoke-X30Change Apply) -eq 14) "reject overlap $prefix"
}
foreach ($prefix in '192.168.2.0/24','10.0.0.0/8','192.169.0.0/16','0.0.0.0/0','172.17.0.0/16') {
    $route.DestinationPrefix = $prefix
    Assert-X30Test ((Get-X30Conflict $state) -eq 0) "unrelated route $prefix"
}
$route.InterfaceIndex = 17
$route.DestinationPrefix = '192.168.1.0/24'
Assert-X30Test ((Invoke-X30Change Apply) -eq 0) 'own connected route allowed'
Assert-X30Test ($changes.Count -eq 0) 'no writes for checks, refusals or already configured adapter'
$addresses = @()
$ipv4.Dhcp = 'Enabled'
Assert-X30Test ((Invoke-X30Change Apply) -eq 16) 'post-apply duplicate rejected'
Assert-X30Test (($changes -join ',') -eq 'False,True' -and $ipv4.Dhcp -eq 'Enabled') 'DHCP rollback'
Write-Output "PASS: $checks offline Wi-Fi checks"
