"""Per-workstation configuration. The local file must never contain passwords."""
import ipaddress
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / "x30.local.json"


def validate(raw):
    if not isinstance(raw, dict) or set(raw) != {"adapter", "ssid", "pc_ip"}:
        raise ValueError("配置文件只允许 adapter、ssid、pc_ip 三个字段，勿保存密码")
    a, s, ip = raw["adapter"], raw["ssid"], raw["pc_ip"]
    if not all(isinstance(v, str) and v.strip() == v and v.isprintable() and v for v in (a,s,ip)):
        raise ValueError("配置字段须为非空文本，不能含换行或首尾空格")
    if len(a)>128 or any(c in a for c in "*?[]"):
        raise ValueError("请输入无线网卡连接名称，不能使用通配符")
    if len(s.encode("utf-8"))>32 or s=="X30_EXAMPLE_5G":
        raise ValueError("请填写机器人实际热点名称，不能使用示例值")
    addr = ipaddress.IPv4Address(ip)
    if addr not in ipaddress.ip_network("192.168.1.0/24") or addr.packed[-1] in (0,1,103,105,106,255):
        raise ValueError("请用未占用的 192.168.1.x 地址，避开网络、网关及机器人地址")
    return a,s,ip


def load(path=CONFIG):
    # Imports, tests and the offline page work before the first setup. A blank
    # SSID never satisfies the live route check.
    if not path.is_file():
        return "WLAN 2", "", "192.168.1.124"
    try:
        return validate(json.loads(path.read_text(encoding="utf-8-sig")))
    except (ValueError,OSError) as exc:
        raise ValueError("本机配置有误，请重新运行 Setup-X30.cmd。"+str(exc)) from exc


if __name__!="__main__":
    ADAPTER, SSID, PC_IP = load()
