"""Show the Windows route, then read one live status response."""
import datetime
import ipaddress
from pathlib import Path
import subprocess
import sys

from check_wlan import route
from x30_settings import ADAPTER, SSID, PC_IP


def wifi_direct(r):
    """Whether Windows will reach the default X30 address on the WLAN subnet."""
    net = ipaddress.ip_network("192.168.1.0/24")
    return (r.get("nic") == r.get("wifi_alias", "WLAN") and r.get("dest") == str(net)
            and r.get("hop") == "0.0.0.0" and bool(r.get("src"))
            and f"{r['src']}/24" in r.get("wlan", [])
            and ipaddress.ip_address(r["src"]) in net
            and r["src"] not in ("192.168.1.103", "192.168.1.105", "192.168.1.106"))


def ready_usb(r):
    return (str(r.get("wifi_alias", "")).casefold() == ADAPTER.casefold() and r.get("target_ssid")
            and r.get("src") == PC_IP and not r.get("gateway") and wifi_direct(r))


def run(log, usb=False):
    log("X30 快速上手 | 仅查询一次电量与运动状态，8 秒超时，不发送运动指令")
    r = route()
    alias = r.get("wifi_alias", "WLAN")
    log(f"{alias} 地址：" + (", ".join(r["wlan"]) or "未连接"))
    log(f"{alias} 网关：" + (r.get("gateway") or "未设置"))
    log(f"到 192.168.1.106 的系统路径：网卡 {r['nic']}，源地址 {r['src']}，"
        f"下一跳 {r['hop']}，匹配网段 {r['dest']}")
    if r.get("x30"):
        if wifi_direct(r):
            log(f"已匹配 {alias} 直连路径：192.168.1.106 ← {r['src']}。仍需收到有效应答。")
        else:
            log(f"未匹配直连路径。请检查 {alias} 的静态 IPv4、地址冲突及实际出接口。")
            if any(a.startswith("192.168.42.") for a in r["wlan"]):
                log(f"{alias} 仍在 192.168.42.x 网段。请核对 X30 专用网卡配置。")
    if usb and not ready_usb(r):
        log(f"未发送查询。请确认 {ADAPTER} 已连接 {SSID}、地址为 {PC_IP}/24、没有默认网关，且系统到 .106 走 {ADAPTER}。")
        return 2
    if not r["src"]:
        log("系统未找到到目标地址的路径，请检查连接。")
        return
    if r["nic"] == "Meta":
        log("注意：系统选择了 Meta。指南原程序会使用系统路径。若这条路径不通往 X30，请先退出，检查网卡选择。")
    if not usb and input("确认电脑已连接自己的 X30，并要按上面路径查询，请输入 1 后回车，其他输入退出：").strip() != "1":
        log("已取消，未发送查询。")
        return
    updated = route()
    if (any(updated.get(k) != r.get(k) for k in ("nic", "src", "hop", "dest", "x30", "idx", "target_ssid"))
            or (usb and not ready_usb(updated))):
        log("到目标的系统路径已经改变，未发送查询。网络稳定后请重新运行。")
        return 2
    with subprocess.Popen([sys.executable, "-B", "-X", "utf8", "-u",
                           str(Path(__file__).with_name("read_x30.py"))],
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                          encoding="utf-8", errors="replace") as p:
        for line in p.stdout:
            log(line.rstrip())
        result = p.wait()
        log(f"程序退出码：{result}")
        return result


if __name__ == "__main__":
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    path = Path(__file__).with_name(f"X30-Guide-{stamp}.txt")
    with path.open("x", encoding="utf-8-sig") as out:
        def log(message):
            print(message, flush=True)
            print(message, file=out, flush=True)
        try:
            code = run(log, usb="--usb" in sys.argv)
        except Exception as exc:
            code = 1
            log(f"启动或网络检查异常：{exc}")
    print("检测结果保存在", path)
    sys.exit(code or 0)
