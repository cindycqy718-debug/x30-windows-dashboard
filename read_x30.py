"""Read a single X30 state on the configured Windows adapter."""
import socket
from xml.etree.ElementTree import ParseError
import check_wlan
import guide_log
import x30
from x30_settings import PC_IP


def read_status():
    if not guide_log.ready_usb(check_wlan.route()):
        raise ValueError("专用网卡、SSID 或源地址不匹配。请运行 X30-WiFi.cmd。")
    with socket.create_connection((x30.NAV, 30000), timeout=8, source_address=(PC_IP, 0)) as sock:
        sock.sendall(x30.request("state", 0))
        fields = x30.reply(sock, "state", 0)["items"]
    print(f"通信成功，电量 {fields['Electricity']}%，运动状态码 {fields['MotionState']}")


if __name__ == "__main__":
    try:
        read_status()
    except socket.timeout:
        raise SystemExit("通信超时，请核对专用网卡路由和机器人服务。")
    except ConnectionRefusedError:
        raise SystemExit("连接被拒绝，请核对导航主机 TCP 30000。")
    except (OSError, EOFError, ValueError, ParseError, RuntimeError) as exc:
        raise SystemExit(f"读取失败，{exc}")
