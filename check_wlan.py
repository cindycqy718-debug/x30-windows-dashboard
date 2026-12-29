"""Read-only WLAN checks for the X30's documented endpoints."""
import base64
import datetime
from x30_settings import ADAPTER, SSID
import ipaddress
import json
import pathlib
import socket
import struct
import subprocess
import time

from x30 import NAV, MOTION, VISION, request, reply
from ros_read import read_ros


def powershell(ps):
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps],
                            capture_output=True, timeout=25,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode:
        raise RuntimeError("Windows 网络查询未完成。请检查 WLAN 连接后重试。")
    return json.loads(result.stdout.decode("utf-8-sig"))


def route():
    if not SSID:
        raise ValueError("请先运行 Setup-X30.cmd 配置机器人网卡和热点")
    ps = r"""
    $ErrorActionPreference='Stop'
    [Console]::OutputEncoding=[System.Text.Encoding]::UTF8
    $alias = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('@@N@@'))
    $targetSsid = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('@@S@@'))
    $adapters = @(Get-NetAdapter -Physical | Where-Object {
        $_.InterfaceType -eq 71 -and $_.Status -eq 'Up' -and $_.Name -eq $alias
    })
    if ($adapters.Count -ne 1) { throw 'Dedicated Wi-Fi adapter disconnected' }
    # Link the live SSID to a hardware GUID, independent of Windows display language.
    $onTarget = $false
    $matchSsid = $false
    foreach ($line in (netsh.exe wlan show interfaces)) {
        if ($line -match '^\s*GUID\s*[:：]\s*\{?([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})\}?\s*$') {
            $onTarget = [guid]$Matches[1] -eq [guid]$adapters[0].InterfaceGuid
        } elseif ($onTarget -and $line -match '^\s*SSID\s*[:：]\s*(.+?)\s*$') {
            $matchSsid = [string]::Equals($Matches[1], $targetSsid, [StringComparison]::Ordinal)
            break
        }
    }
    $alias = $adapters[0].Name
    $a = @(Get-NetIPAddress -InterfaceAlias $alias -AddressFamily IPv4 -ErrorAction SilentlyContinue |
           Where-Object { $_.AddressState -eq 'Preferred' })
    $r = @(Find-NetRoute -RemoteIPAddress 192.168.1.106 -ErrorAction SilentlyContinue)
    $ip = $r | Where-Object IPAddress | Select-Object -First 1
    $via = $r | Where-Object DestinationPrefix | Select-Object -First 1
    $gw = Get-NetRoute -InterfaceAlias $alias -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue |
          Sort-Object RouteMetric | Select-Object -First 1 -ExpandProperty NextHop
    $idx = ($a | Select-Object -First 1).InterfaceIndex
    $path = @()
    if ($idx) {
        $path = @(Find-NetRoute -InterfaceIndex $idx -RemoteIPAddress 192.168.1.106 -ErrorAction SilentlyContinue)
    }
    $local = $path | Where-Object IPAddress | Select-Object -First 1
    $next = $path | Where-Object DestinationPrefix | Select-Object -First 1
    [pscustomobject]@{
        wlan=@($a | ForEach-Object { "$($_.IPAddress)/$($_.PrefixLength)" })
        nic=$ip.InterfaceAlias
        src=$ip.IPAddress
        hop=$via.NextHop
        dest=$via.DestinationPrefix
        gateway=$gw
        idx=$idx
        wifi_alias=$alias
        x30=$matchSsid
        target_ssid=$matchSsid
        wifi_src=$local.IPAddress
        wifi_next=$next.NextHop
        wifi_dest=$next.DestinationPrefix
    } | ConvertTo-Json -Compress
    """
    return powershell(ps.replace("@@N@@", base64.b64encode(ADAPTER.encode()).decode("ascii"))
                      .replace("@@S@@", base64.b64encode(SSID.encode()).decode("ascii")))


def connectivity(src):
    # Only the known robot addresses and the WLAN default gateway, no discovery.
    source = str(ipaddress.IPv4Address(src))
    return powershell(r"""
    $ErrorActionPreference='Stop'
    [Console]::OutputEncoding=[System.Text.Encoding]::UTF8
    $idx = (Get-NetIPAddress -IPAddress 'SOURCE_IP' -AddressFamily IPv4 -ErrorAction Stop |
            Select-Object -First 1).InterfaceIndex
    $gw = Get-NetRoute -InterfaceIndex $idx -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue |
          Sort-Object RouteMetric | Select-Object -First 1 -ExpandProperty NextHop
    $targets = @('192.168.1.103','192.168.1.105','192.168.1.106')
    if ($gw -like '192.168.1.*' -and $gw -notin $targets) { $targets = @($gw) + $targets }
    $ping = New-Object System.Net.NetworkInformation.Ping
    $results = foreach ($target in $targets) {
        $route = @(Find-NetRoute -RemoteIPAddress $target -ErrorAction SilentlyContinue)
        $link = $route | Where-Object IPAddress | Select-Object -First 1
        $via = $route | Where-Object DestinationPrefix | Select-Object -First 1
        $safe = ($link.InterfaceIndex -eq $idx -and $link.IPAddress -eq 'SOURCE_IP' -and
                 $via.DestinationPrefix -eq '192.168.1.0/24' -and $via.NextHop -eq '0.0.0.0')
        $status='Skipped'
        $neighbor='Unknown'
        if ($safe) {
            try { $status = $ping.Send([ipaddress]$target,1300).Status.ToString() }
            catch { $status = 'NoReply' }
            $entry = Get-NetNeighbor -InterfaceIndex $idx -IPAddress $target -ErrorAction SilentlyContinue |
                     Select-Object -First 1
            if ($entry) { $neighbor=$entry.State.ToString() }
        }
        [pscustomobject]@{ip=$target; status=$status; neighbor=$neighbor; direct=$safe}
    }
    $ping.Dispose()
    ConvertTo-Json -InputObject @($results) -Compress
    """.replace("SOURCE_IP", source))


def read_battery(log):
    previous = socket.getdefaulttimeout()
    try:
        socket.setdefaulttimeout(4)
        log("改用感知主机 .105 的 ROS 1 接口，只读一次 /battery/level。")
        row = next(read_ros(VISION, "/battery/level", 1))
        value = row["data"]["value"]
        if type(value) not in (int, float) or not 0 <= value <= 100:
            raise ValueError("电量数值不符合预期")
        log(f"收到 ROS 电量：{value}%。请对照手柄核实。导航 TCP 仍需单独验证。")
    except Exception as exc:
        log(f"感知主机未读到有效电量：{exc}")
    finally:
        socket.setdefaulttimeout(previous)


def route_unchanged(before, log, stage):
    current = route()
    changed = [f"{key}: {before.get(key)} -> {current.get(key)}"
               for key in before if before.get(key) != current.get(key)]
    if changed:
        log(f"{stage}前网络信息有变化，停止后续查询。" + "，".join(changed))
        return False
    return True


def check_robot_wifi(r, log):
    """Check the confirmed X30 hotspot without modifying any system routes."""
    log(f"限定 {r.get('wifi_alias', 'WLAN')} 后，目标 {NAV}，源地址 {r['wifi_src']}，"
        f"路由 {r['wifi_dest']}，下一跳 {r['wifi_next']}。")
    if not r["x30"]:
        log("没有识别到指定机器人热点，停止查询。请核对实际热点名称。")
        return
    subnet = ipaddress.ip_network("192.168.42.0/24")
    src = r["wifi_src"]
    hop = r["wifi_next"]
    if (not r["idx"] or not src or f"{src}/24" not in r["wlan"] or
            ipaddress.ip_address(src) not in subnet or not hop or
            ipaddress.ip_address(hop) not in subnet or hop == src):
        log("未找到经 X30 无线网段到导航主机的可用下一跳，未发包。请核对交付网络或改用机尾调试口。")
        return
    log("请确认当前是这台 X30 的独立热点。只通过 WLAN 查询默认导航地址 192.168.1.106:30000。")
    if input("输入 1 再按回车开始，其他输入取消：").strip() != "1":
        log("已取消。")
        return
    if not route_unchanged(r, log, "指定 WLAN 连接"):
        return
    if not query_tcp(log, src, r["idx"]):
        log("此结果无法确认热点是否转发至内部主机。未尝试其他地址，也未修改路由。")
    else:
        log("以上结果仅验证绑定 WLAN 的查询。普通程序可能仍会经其他网卡发送。")


def check(log):
    r = route()
    alias = r.get("wifi_alias", "WLAN")
    log(f"选中网卡 {alias}，地址：" + (", ".join(r["wlan"]) or "未连接"))
    log(f"系统默认到 {NAV} 的网卡：{r['nic']}，源地址：{r['src']}，目标网段：{r['dest']}")
    log(f"{alias} 默认网关：{r.get('gateway') or '未设置'}")
    if not r.get("x30"):
        log("未匹配指定热点，未发包。请核对 x30.local.json、实际 Wi-Fi 和 Windows 位置权限。")
        return
    if any(ipaddress.ip_interface(a).network == ipaddress.ip_network("192.168.42.0/24") for a in r["wlan"]):
        check_robot_wifi(r, log)
        return
    if not any(ipaddress.ip_interface(a).network == ipaddress.ip_network("192.168.1.0/24")
               for a in r["wlan"]):
        log("未发送查询。WLAN 不在默认网段 192.168.1.0/24。请确认已连接机器狗自身的 Wi-Fi。若已连上，请保留日志，先不要手动改 IP。")
        return
    if (r["nic"] != alias or f"{r['src']}/24" not in r["wlan"] or
            r["dest"] != "192.168.1.0/24" or r["hop"] != "0.0.0.0"):
        log("未发送查询。到机器狗的路径没有直接走 WLAN，请核对 VPN 或其他网卡路由。")
        return
    if r["src"] in ("192.168.1.103", "192.168.1.105", NAV):
        log("电脑地址与机器人默认地址重合，未发送查询。")
        return
    log("确认已连接本机 X30 的 Wi-Fi 或其现场网关后，检测已知地址，仅读取状态或电量。")
    if input("输入 1 再按回车开始，其他输入取消：").strip() != "1":
        log("已取消。")
        return
    if not route_unchanged(r, log, "连通性检查"):
        return
    log("正在检查各地址，请保持 Wi-Fi 连接，等待结果保存。")
    results = connectivity(r["src"])
    direct = set()
    names = {MOTION:"运动主机", VISION:"感知主机", NAV:"导航主机"}
    for item in results:
        ip = item["ip"]
        label = names.get(ip, "网关")
        if not item["direct"]:
            log(f"{label} {ip} 未走当前 WLAN 直连，跳过。")
            continue
        direct.add(ip)
        log(f"{label} {ip}  Ping={item['status']}  邻居状态={item['neighbor']}")
    if NAV not in direct:
        log("导航主机未走 WLAN 直连，停止测试。")
        return
    if not route_unchanged(r, log, "TCP 连接"):
        return
    if not any(x["status"] == "Success" for x in results if x["ip"] in names):
        log("三台主机均未回复 Ping，仍会尝试应用层通信。")
    if query_tcp(log, r["src"]):
        return
    missing = {MOTION, VISION, NAV} - direct
    if missing:
        log("跳过 ROS 查询，以下目标未走 WLAN 直连：" + ", ".join(sorted(missing)))
    elif route_unchanged(r, log, "ROS 查询"):
        read_battery(log)
    if all(any(x["ip"] == ip and x["neighbor"] in ("Incomplete","Unreachable")
               and x["status"] != "Success" for x in results) for ip in names):
        log("检查时三个默认地址都未解析成功。若使用现场网关，建议核对是否有独立的 X30 Wi-Fi 或用尾部调试网口做对照。")


def connect_wifi(src, idx):
    # Windows IP_UNICAST_IF takes a DWORD in network byte order (per socket).
    option = getattr(socket, "IP_UNICAST_IF", 31)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.settimeout(4)
        sock.setsockopt(socket.IPPROTO_IP, option, struct.pack("!I", idx))
        sock.bind((src, 0))
        sock.connect((NAV, 30000))
        return sock
    except BaseException:
        sock.close()
        raise


def query_tcp(log, src, idx=None):
    try:
        s = (connect_wifi(src, idx) if idx is not None else
             socket.create_connection((NAV, 30000), timeout=4, source_address=(src, 0)))
    except OSError as exc:
        log(f"TCP 连接失败：{exc}。请核对智能控制器是否开机、实际 IP、服务及网关隔离设置。")
        return False
    try:
        with s:
            log(f"TCP 连接成功：{NAV}:30000。开始查询基础状态 1002。")
            for i in range(3):
                if i:
                    time.sleep(1)
                s.sendall(request("state", i))
                result = reply(s, "state", i)
                d = result["items"]
                log(f"第 {i+1} 次有效应答  机端时间 {result['robot_time']}  电量 {d['Electricity']}%  "
                    f"运动状态 {d['MotionState']}  前向速度 {d.get('Speed', '未知')}  定位 {d.get('Location', '未知')}")
    except Exception as exc:
        log(f"TCP 已连接，但三次读取未全部完成：{exc}")
        return False
    log("成功收到 3 次状态回复。请核对电量和手柄是否一致，运动状态 0 表示趴下。")
    return True


if __name__ == "__main__":
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    path = pathlib.Path(__file__).with_name("X30-WLAN-" + stamp + ".txt")
    print("X30 无线连接只读检测 v3.0，正在核对网卡和路由…")
    with path.open("x", encoding="utf-8-sig") as f:
        def log(line):
            print(line)
            print(line, file=f, flush=True)
        try:
            check(log)
        except Exception as exc:
            log(f"检测未完成：{exc}。请保留以上结果。")
    print("结果已保存到", path)
