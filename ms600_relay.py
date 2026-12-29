"""Optional manual Linux relay for a dedicated, idle MS600 USB/RS485 port.

The operator must verify the instrument, serial settings and exclusive access.
Only ms600_reader.poll6 issues serial requests. No network command channel.
"""
import argparse
import glob
import json
import os
import re
import signal
import socket
import stat
import struct
import sys
import threading
from contextlib import nullcontext
from x30_settings import PC_IP


SOURCES = ("192.168.1.105", "192.168.1.106")
DESTINATION = (PC_IP, 48306)
BAUDS = (1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200)


def _check(port, baud, address, source):
    if not re.fullmatch(r"/dev/tty(?:USB|ACM)[0-9]+", port):
        raise ValueError("仅允许 /dev/ttyUSB数字 或 /dev/ttyACM数字")
    if type(baud) is not int or baud not in BAUDS:
        raise ValueError("请指定检测仪实际波特率")
    if type(address) is not int or not 1 <= address <= 247:
        raise ValueError("必须指定 Modbus 单播地址 1–247")
    if source not in SOURCES:
        raise ValueError("源地址必须是 .105 或 .106 机载主机")


def _holders(port, own_fd=None):
    """Compare character device numbers to catch holders using alternate names."""
    target = os.lstat(port)
    if not stat.S_ISCHR(target.st_mode):
        raise ValueError("串口必须是直接字符设备，不能是文件或软链接")
    if own_fd is not None and os.fstat(own_fd).st_rdev != target.st_rdev:
        raise OSError("串口设备已变化")
    pids = [pid for pid in os.listdir("/proc") if pid.isdigit()]
    if str(os.getpid()) not in pids:
        raise OSError("无法检查 Linux /proc 进程信息")
    busy, partial = set(), False
    for pid in pids:
        directory = "/proc/" + pid + "/fd"
        try:
            for fd in os.listdir(directory):
                if int(pid) == os.getpid() and fd == str(own_fd):
                    continue
                try:
                    info = os.stat(directory + "/" + fd)
                except (FileNotFoundError, ProcessLookupError):
                    continue  # An unrelated fd closed while being enumerated.
                if stat.S_ISCHR(info.st_mode) and info.st_rdev == target.st_rdev:
                    busy.add(int(pid))
        except (FileNotFoundError, ProcessLookupError):
            continue
        except PermissionError:
            partial = True
    return sorted(busy), partial


def _free(port, own_fd=None):
    busy, partial = _holders(port, own_fd)
    if busy:
        raise ValueError(f"串口已被 PID {busy} 占用。请保留原服务，不要抢占。")
    if partial and own_fd is None:
        print("部分进程不可见。仅在已独立确认串口空闲后方可使用。", file=sys.stderr)


def list_ports():
    """Only enumerate device nodes and visible holders. Never open a port."""
    rows = []
    for port in sorted(glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*")):
        if not re.fullmatch(r"/dev/tty(?:USB|ACM)[0-9]+", port):
            continue
        try:
            pids, partial = _holders(port)
            rows.append(dict(port=port, pids=pids, busy=bool(pids), partial=partial, error=""))
        except (OSError, ValueError) as exc:
            rows.append(dict(port=port, pids=[], busy=False, partial=True, error=str(exc)))
    return rows


def _claim(fd):
    # pyserial's flock only coordinates cooperative users. Also disallow
    # subsequent unprivileged opens at the kernel TTY layer.
    import fcntl
    import termios
    fcntl.ioctl(fd, termios.TIOCEXCL)


def _packet(address, seq, frames):
    if len(frames) != 6 or any(not isinstance(f, bytes) or len(f) != 33 or f[:3] != bytes((address, 3, 28))
                               for f in frames):
        raise ValueError("需要同地址的六帧 03 读取响应")
    return b"MS6R" + struct.pack("!BI", address, seq) + b"".join(frames)


def relay(port, baud, address, source, cancel, *, confirm_free_port=False, stdio=False):
    """Run one confirmed session. A transport or sensor failure ends the session."""
    _check(port, baud, address, source)
    if confirm_free_port is not True:
        raise ValueError("请确认已获授权、仪器连接和参数正确、无程序或其他主站占用")
    if sys.platform != "linux":
        raise OSError("转发端仅支持机载 Linux")
    import ms600_reader as reader
    if cancel.is_set():
        return
    with (nullcontext() if stdio else socket.socket(socket.AF_INET, socket.SOCK_DGRAM)) as udp:
        if not stdio:
            udp.settimeout(1)
            udp.bind((source, 0))
        _free(port)
        if cancel.is_set():
            return
        with reader.serial.Serial(port=port, baudrate=baud, timeout=.5, write_timeout=.5,
                                  exclusive=True) as device:
            fd = device.fileno()
            _claim(fd)
            _free(port, fd)
            seq = 1
            while not cancel.is_set():
                frames = reader.poll6(device, address, baud, cancel)
                if cancel.is_set():
                    break
                data = _packet(address, seq, frames)
                if stdio:
                    print("MS600 " + data.hex(), flush=True)
                elif udp.sendto(data, DESTINATION) != len(data):
                    raise OSError("UDP 数据报未完整提交")
                if seq == 1 and not stdio:
                    print(f"已向 {PC_IP}:48306 提交首组读数，请在电脑确认接收。", file=sys.stderr)
                if seq == 0xffffffff or cancel.wait(1.0):
                    break
                seq += 1


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["--list-ports"]:
        print(json.dumps(list_ports(), ensure_ascii=True), flush=True)
        return 0
    parser = argparse.ArgumentParser(allow_abbrev=False,
                                     description="MS600 只读单播转发。未获授权或未确认端口空闲时请勿运行。")
    parser.add_argument("--list-ports", action="store_true", help="单独指定，仅输出串口占用 JSON")
    parser.add_argument("--port", required=True, help="/dev/ttyUSB数字 或 /dev/ttyACM数字")
    parser.add_argument("--baud", type=int, choices=BAUDS, required=True)
    parser.add_argument("--address", type=int, required=True)
    parser.add_argument("--source", choices=SOURCES, required=True)
    parser.add_argument("--confirm-free-port", action="store_true", required=True,
                        help="已获授权且确认线路、参数正确，没有其他程序或主站占用")
    parser.add_argument("--stdio", action="store_true", help="通过标准输出打印 MS600 十六进制包，禁用 UDP")
    args = parser.parse_args(argv)
    if vars(args).pop("list_ports"):
        parser.error("--list-ports 必须单独使用")
    cancel = threading.Event()
    try:
        _check(args.port, args.baud, args.address, args.source)
        if sys.platform != "linux":
            raise OSError("仅在机载 Linux 上手动运行")
        print(f"{args.port}  {args.baud}  8N1  地址 {args.address}。未经授权或未确认空闲时禁止占用。",
              file=sys.stderr)
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: cancel.set())
        relay(**vars(args), cancel=cancel)
    except (EOFError, KeyboardInterrupt):
        return 1
    except (ValueError, OSError, ImportError) as exc:
        if not cancel.is_set():
            print(f"转发已停止，未自动重试。{exc}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
