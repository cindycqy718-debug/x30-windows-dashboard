"""X30 read-only diagnostics. Python 3.9+, standard library only."""
import argparse
import collections
import contextlib
import datetime
import json
import math
import socket
import struct
import sys
import time
import xml.etree.ElementTree as ET
import xmlrpc.client as rpc

MOTION = "192.168.1.103"
VISION = "192.168.1.105"
NAV = "192.168.1.106"
SYNC = bytes.fromhex("EB 90 EB 90")
HEADER = struct.Struct("<4sHH8x")
QUERIES = {"state": 1002, "battery": 2001, "motors": 1008, "task": 1007, "obstacle": 2002}
STATES = {0:"趴下", 1:"起立中", 2:"初始站立", 3:"力控站立", 4:"踏步",
          5:"趴下中", 6:"软急停或摔倒", 16:"RL"}


def exact(s, n):
    data = bytearray()
    while len(data) < n:
        chunk = s.recv(n - len(data))
        if not chunk:
            raise EOFError("对端提前断开")
        data.extend(chunk)
    return bytes(data)


def frame(type_id, command, items, seq):
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    data = ('<?xml version="1.0" encoding="UTF-8"?><PatrolDevice>'
            f'<Type>{type_id}</Type><Command>{command}</Command>'
            f'<Time>{stamp}</Time>{items}</PatrolDevice>').encode()
    return HEADER.pack(SYNC, len(data), seq) + data


def request(kind, seq):
    return frame(QUERIES[kind], 1, "<Items/>", seq)


def reply(s, kind, seq):
    magic, size, ident = HEADER.unpack(exact(s, 16))
    if (magic, ident) != (SYNC, seq):
        raise ValueError(f"同步头或报文 ID 不符 {magic.hex()} / {ident}")
    root = ET.fromstring(exact(s, size))
    if root.tag != "PatrolDevice" or root.findtext("Type") != str(QUERIES[kind]) or root.findtext("Command") != "1":
        raise ValueError("非预期响应，ErrorCode=" + str(root.findtext("Items/ErrorCode")))
    fields = {node.tag:node.text for node in root.findall("Items/*")}
    required = {"state": ("MotionState", "Electricity"), "battery": ("BatteryLevel",),
                "motors": ("LeftFrontSway",), "task": ("Status",), "obstacle": ("ObsState",)}
    if not all(fields.get(k) for k in required[kind]):
        raise ValueError("响应缺少必要字段")
    if kind == "state":
        nums = [float(v) for v in fields.values()]
        if not all(map(math.isfinite, nums)) or not any(nums):
            raise ValueError("状态全零或无效，检查定位导航程序")
        if not float(fields["MotionState"]).is_integer() or not 0 <= float(fields["Electricity"]) <= 100:
            raise ValueError("状态或电量字段无效")
    return dict(robot_time=root.findtext("Time"), items=fields)


def decode(packet):
    if len(packet) < 12:
        raise ValueError("短帧")
    code, n, typ = struct.unpack_from("<III", packet)
    p = packet[12:]
    if typ == 0 and not p:
        return code, {"value":struct.unpack_from("<i", packet, 4)[0]}
    if typ != 1 or len(p) != n:
        raise ValueError("指令类型或长度不符")
    if code == 0x1008 and n in (72, 88):
        fmt = "<15sx2i" + ("4i" if n == 72 else "4q") + "4f10B2xI"
        v = struct.unpack(fmt, p)
        return code, dict(layout_bytes=n, mileage_cm=v[1:3], times_s=v[3:7],
                          joystick=v[7:11], nonmanual=v[11], emergency_source=v[12], errors=v[-1])
    if code == 0x1009 and n == 60:
        v = struct.unpack("<BB2x9fII10B2x", p)
        return code, dict(state=v[0], label=STATES.get(v[0], "未知"), gait=v[1],
                          xy_yaw=v[4:7], vx_vy_wz=v[7:10], distance_cm=v[10], pos_ctrl=v[14])
    if code == 0x100A and n == 184:
        v = struct.unpack("<i45f", p)
        return code, dict(timestamp_raw=v[0], rpy_deg=v[1:4], omega_rad_s=v[4:7],
                          acc_m_s2=v[7:10], joint_rad=v[10:22], joint_rad_s=v[22:34], torque_Nm=v[34:46])
    if code == 0x100B and n == 68:
        v = struct.unpack("<12f12B2f", p)
        return code, dict(motor_C=v[:12], driver_C=v[12:24], cpu_C=v[24], cpu_MHz=v[25])
    if code == 0x21050F0A and n == 40:
        volts, current = struct.unpack_from("<Hh", p)
        return code, dict(voltage_V=volts, current_10mA=current, battery_pct=p[19])
    return code, {"unparsed_bytes":n}


def report(f, row, display=True):
    line = json.dumps(row, ensure_ascii=False, allow_nan=False)
    if f:
        f.write(line + "\n")
    if display:
        print(line)


def listen(args, f):
    counts, last = collections.Counter(), {}
    invalid = 0
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind((args.bind, args.port))
        s.settimeout(0.2)
        start = time.monotonic()
        print(f"被动监听 {s.getsockname()}，仅接收 {args.host}，时长 {args.seconds} s")
        while time.monotonic() - start < args.seconds:
            try:
                packet, addr = s.recvfrom(65535)
            except socket.timeout:
                continue
            if addr[0] != args.host:
                continue
            now = time.monotonic()
            try:
                code, data = decode(packet)
                tag = f"0x{code:X}"
                row = dict(pc_ns=time.time_ns(), code=tag, data=data)
                if f:
                    row["raw_hex"] = packet.hex()
                show = now - last.get(code, -math.inf) >= 1
                report(f, row, show)
                if show:
                    last[code] = now
                counts[tag] += 1
            except ValueError:
                invalid += 1
        elapsed = time.monotonic() - start
    print("有效帧统计 (Hz)", {k:round(v / elapsed, 1) for k,v in counts.items()}, "丢弃帧", invalid)
    if not counts:
        raise ValueError("没有有效帧。核对上报列表、接收 IP、端口、防火墙及协议版本。")


def run():
    parser = argparse.ArgumentParser(description="X30 只读工具，不会发送运动指令。")
    sub = parser.add_subparsers(dest="mode", required=True)
    for name, host in [("tcp", NAV), ("udp", MOTION), ("ros", VISION)]:
        p = sub.add_parser(name)
        p.add_argument("--host", default=host)
        p.add_argument("--out", help="新建 JSONL，不覆盖已有文件")
        if name == "tcp":
            p.add_argument("--query", choices=QUERIES, default="state")
        if name == "udp":
            p.add_argument("--port", type=int, default=30001)
            p.add_argument("--bind", default="0.0.0.0")
            p.add_argument("--seconds", type=int, default=10)
        else:
            p.add_argument("--count", type=int, default=1)
        if name == "ros":
            p.add_argument("topic", nargs="?", help="不填则列出当前发布的话题")
            p.add_argument("--pcd", help="将单帧 PointCloud2 导出为 XYZ 点云")
    args = parser.parse_args()
    duration = args.seconds if args.mode == "udp" else args.count
    if not 1 <= duration <= 86400:
        parser.error("次数或秒数需在 1–86400 内")
    socket.setdefaulttimeout(4)
    with (open(args.out, "x", encoding="utf-8") if args.out else contextlib.nullcontext()) as f:
        if args.mode == "udp":
            listen(args, f)
        elif args.mode == "ros":
            from ros_read import read_ros
            for row in read_ros(args.host, args.topic, args.count, args.pcd):
                report(f, row)
        else:
            with socket.create_connection((args.host, 30000)) as s:
                for i in range(args.count):
                    if i:
                        time.sleep(1)
                    s.sendall(request(args.query, i))
                    report(f, dict(pc_ns=time.time_ns(), **reply(s, args.query, i)))


if __name__ == "__main__":
    try:
        run()
    except (OSError, EOFError, ValueError, ET.ParseError, rpc.Error, struct.error) as exc:
        sys.exit(f"读取失败：{exc}")
    except KeyboardInterrupt:
        sys.exit(130)
