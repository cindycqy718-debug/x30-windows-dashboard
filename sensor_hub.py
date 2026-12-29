"""Read-only ROS 1 subscriber for X30. Standard library only.

Only the 105 master and publisher aliases confirmed on this robot are accepted.
The PC initiates all sockets from the dedicated adapter. There are no ROS
publishers, master registrations, parameter writes, or shell commands.
"""
import collections
import contextlib
import csv
import http.client
import io
import math
import select
import socket
import struct
import threading
import time
import xmlrpc.client as rpc
import zipfile
from urllib.parse import urlsplit
from x30_settings import PC_IP

from ros_read import Reader, pack, parse

HOST = "192.168.1.105"
MASTER = 11311
NODE = "/x30_pc_instruments"
MAX_CLOUD = 30000
LIDAR_RATES = (0, 1, 2.5, 5, 10)
HISTORY_SECONDS = 10
HISTORY_LIMIT = 2500  # per stream, 200 Hz nominal plus room for batching
BATTERY_TYPE = "message_transformer_cpp/BatteryData"
# Both versions of the receiver on .105 advertise this BatteryData schema.
BATTERY_SCHEMA = "8a8467ba282ceca6104334e04df944ec"
BATTERY_HEADER = struct.Struct("<Hh7H5BI")
# Key, ROS topic, type, maximum display age (seconds), publisher restriction.
TOPICS = {
    "imu":         ("/imu/data", "sensor_msgs/Imu", .45, None),
    "joints":      ("/joint_states", "sensor_msgs/JointState", .45, None),
    "odom":        ("/leg_odom", "nav_msgs/Odometry", .55, None),
    "velocity":    ("/robot_velocity", "geometry_msgs/Twist", 2.8, None),
    "state":       ("/robot_basic_state", "std_msgs/Int32", .45, None),
    "gait":        ("/robot_gait_state", "std_msgs/Int32", .55, None),
    "mode":        ("/control_mode", "std_msgs/UInt8", 4.2, None),
    "vel_source":  ("/vel_source_state", "std_msgs/Int32", .8, None),
    "brake_mode":  ("/brake_mode_state", "std_msgs/Int32", .8, None),
    "motor_temp":  ("/motor_temperature", "std_msgs/Float32MultiArray", 3.5, None),
    "driver_temp": ("/driver_temperature", "std_msgs/UInt8MultiArray", 3.5, None),
    "cpu_temp":    ("/motion_cpu/temperature", "std_msgs/Float32", 3.5, None),
    "battery":     ("/battery/level", "std_msgs/UInt8", 4.2, None),
    "battery_state": ("/battery_state", BATTERY_TYPE, 2.8, "/receiver"),
    "mileage":       ("/mileage/current_mileage", "std_msgs/Int32", 4.5, "/receiver"),
    "mileage_total": ("/mileage/total_mileage", "std_msgs/Int32", 4.5, "/receiver"),
    "run_time":      ("/run_time/current_run_time", "std_msgs/Int64", 4.5, "/receiver"),
    "run_time_total":("/run_time/total_run_time", "std_msgs/Int64", 4.5, "/receiver"),
    "motion_time":   ("/run_time/current_motion_time", "std_msgs/Int64", 4.5, "/receiver"),
    "motion_time_total": ("/run_time/total_motion_time", "std_msgs/Int64", 4.5, "/receiver"),
    "handle":        ("/handle_state", "geometry_msgs/Twist", .45, "/receiver"),
    "charge_manager":("/charge_manager_state", "std_msgs/Int32", 3.0, "/charge_node"),
    "errors":      ("/error_state", "std_msgs/UInt32", 4.2, "/receiver"),
    "lidar_errors":("/error_state", "std_msgs/UInt32", 4.2, "/livox_lidar_publisher2"),
    "lidar":       ("/lidar_points", "sensor_msgs/PointCloud2", 1.35, None),
}


def _resolve_source(key, topics, pubs):
    """Match observed firmware variants without mixing motion and LiDAR events."""
    topic, kind, _, prefer = TOPICS[key]
    if key == "lidar_errors" and "/lidar/error_state" in topics:
        topic = "/lidar/error_state"  # 4.3.1 splits these two event streams.
    if topics.get(topic) != kind:
        raise ValueError("话题未发布或类型不符")
    candidates = pubs.get(topic, [])
    if prefer == "/receiver":
        candidates = [p for p in candidates if p in ("/receiver", "/transfer_receiver")]
    elif prefer:
        candidates = [p for p in candidates if p == prefer]
    if len(candidates) != 1:
        raise ValueError("没有匹配的唯一发布者")
    return topic, candidates[0]


def _port(host, port):
    # Avoid DNS lookups for the robot-local name 'ysc' (unresolvable on Windows).
    if host not in ("ysc", HOST) or type(port) is not int or port < 1024 or port > 65535:
        raise ValueError("ROS 公布的主机或端口与已验证的 .105 感知主机不一致")
    return port


def _rpc(src, port, method, *args):
    if method not in {"getPublishedTopics", "getSystemState", "lookupNode", "requestTopic"}:
        raise ValueError("仅允许 ROS 订阅操作")
    body = rpc.dumps((NODE,) + args, methodname=method).encode()
    with contextlib.closing(http.client.HTTPConnection(
            HOST, port, timeout=2.5, source_address=(src, 0))) as conn:
        conn.request("POST", "/", body, {"Content-Type": "text/xml"})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError(f"ROS XML-RPC HTTP {response.status}")
        params, _ = rpc.loads(response.read(2 << 20))
    status, message, result = params[0]
    if status != 1:
        raise ValueError(str(message)[:120])
    return result


def _exact(sock, size):
    buf = bytearray(size)
    view = memoryview(buf)
    pos = 0
    while pos < size:
        n = sock.recv_into(view[pos:])
        if not n:
            raise EOFError("TCPROS 发布端已断开")
        pos += n
    return buf


def _handshake(s, topic, kind):
    schema = BATTERY_SCHEMA if kind == BATTERY_TYPE else "*"
    headers = ["callerid=" + NODE, "type=" + kind, "topic=" + topic, "md5sum=" + schema, "tcp_nodelay=1"]
    s.sendall(pack(b"".join(pack(v.encode()) for v in headers)))
    r = Reader(lambda n: _exact(s, n))
    raw = r.blob()
    header = io.BytesIO(raw)
    fields = Reader(header.read)
    info = {}
    while header.tell() < len(raw):
        key, val = fields.string().split("=", 1)
        info[key] = val
    if "error" in info or info.get("type") != kind:
        raise ValueError(info.get("error", "TCPROS 话题类型不符")[:120])
    if kind == BATTERY_TYPE and info.get("md5sum") != BATTERY_SCHEMA:
        raise ValueError("电池消息定义与实测版本不匹配")
    return r


def _rpy(q):
    norm = math.hypot(*q)
    if not math.isfinite(norm) or not .9 < norm < 1.1:
        return None
    x, y, z, w = (v/norm for v in q)
    roll = math.atan2(2*(w*x+y*z), 1-2*(x*x+y*y))
    pitch = math.asin(max(-1, min(1, 2*(w*y-z*x))))
    yaw = math.atan2(2*(w*z+x*y), 1-2*(y*y+z*z))
    return [math.degrees(v) for v in (roll, pitch, yaw)]


def _battery_data(raw):
    if len(raw) < BATTERY_HEADER.size:
        raise ValueError("电池消息不完整")
    (voltage, current, _remaining, _nominal, cycles, _date, _lo, _hi, protected,
     _version, level, _mos, _quantity, ntc, count) = BATTERY_HEADER.unpack_from(raw)
    if level > 100 or ntc > count or count > 64 or len(raw) != BATTERY_HEADER.size+4*count:
        raise ValueError("电池电量或温度数组异常")
    # Firmware reports three sensors in a four-element array. The final
    # unused slot can contain uninitialised bytes. Do not interpret it.
    temps = struct.unpack_from(f"<{ntc}f", raw, BATTERY_HEADER.size)
    # Preserve both integer fields without scaling: current units vary
    # between vendor documents. The measured voltage field reads 81.
    return dict(level=level, voltage=voltage, current_raw=current, cycles=cycles,
                protected_state=protected, ntc=ntc, temperatures=temps)


def _parse(kind, raw):
    if kind == BATTERY_TYPE:
        obj = _battery_data(raw)
    elif kind.endswith("MultiArray"):
        r = Reader(io.BytesIO(raw).read)
        for _ in range(r.length(8)):
            r.string()
            r.numbers("II")
        offset = r.length(128)
        n = r.length(256)
        fmt = {"std_msgs/UInt8MultiArray": "B", "std_msgs/Float32MultiArray": "f"}[kind]
        values = r.numbers(str(n) + fmt)[offset:]
        if len(values) != 12:
            raise ValueError("温度数组不是 12 项")
        obj = {"value": values}
    else:
        obj = parse(kind, raw)
    if len(obj.get("frame", "")) > 256:
        raise ValueError("传感器坐标系名称过长")
    if kind == "sensor_msgs/JointState":
        if any(not name or len(name) > 128 for name in obj["name"]):
            raise ValueError("无效关节名称")
        if len(obj["name"]) != 12 or len(set(obj["name"])) != 12 or len(obj["position"]) != 12 or any(
                len(obj[k]) not in (0, 12) for k in ("effort", "velocity")):
            raise ValueError("关节名称或数据尺寸不符")
    if "xyzw" in obj:
        obj["rpy_deg"] = _rpy(obj["xyzw"]) if obj.get("orientation_available", True) else None
    for v in obj.values():
        for sample in v if isinstance(v, (list,tuple)) else (v,):
            if isinstance(sample, float) and not math.isfinite(sample):
                raise ValueError("丢弃非有限传感器样本")
    return obj


def _points(raw):
    """Pack unique finite points into raw little-endian Float32 XYZI tuples."""
    stream = io.BytesIO(raw)
    r = Reader(stream.read)
    seq, secs, ns = r.numbers("III")
    frame = r.string()
    height, width = r.numbers("II")
    fields = {}
    for _ in range(r.length(256)):
        name = r.string()
        fields[name] = r.numbers("IBI")
    order = ">" if r.numbers("B")[0] else "<"
    step, stride = r.numbers("II")
    nbytes = r.length(32 << 20)
    if (not height or not width or not step or width*height > 500000 or stride < width*step
            or nbytes != height*stride or stream.tell()+nbytes+1 != len(raw)):
        raise ValueError("点云为空或长度不正确")
    payload = memoryview(raw)[stream.tell():-1]
    # .105 publishes 26 bytes/point, including tag, line and timestamp.
    # Build offsets once per frame, including padding on differently packed firmware.
    dims = ["x", "y", "z"] + (["intensity"] if "intensity" in fields else [])
    if any(k not in fields for k in dims):
        raise ValueError("点云缺少 XYZ")
    layout = sorted(dims, key=lambda k:fields[k][0])
    fmt, cursor = order, 0
    for key in layout:
        off, dtype, count = fields[key]
        if (not 1 <= dtype <= 8 or count != 1 or off < cursor or off >= step
                or (key != "intensity" and dtype not in (7, 8))):
            raise ValueError("不支持的点云字段布局")
        typ = "bBhHiIfd"[dtype-1]
        fmt += f"{off-cursor}x{typ}"
        cursor = off + struct.calcsize(order+typ)
    if cursor > step:
        raise ValueError("点云字段越界")
    unpack = struct.Struct(fmt + f"{step-cursor}x")
    positions = [layout.index(key) for key in dims]
    points = []
    seen = set()
    finite = math.isfinite
    direct = layout == dims
    with_intensity = len(dims) == 4
    for y in range(height):
        row = payload[y*stride:y*stride+step*width]
        for v in unpack.iter_unpack(row):
            if not direct:
                v = tuple(v[i] for i in positions)
            x,yv,z = v[:3]
            intensity = v[3] if with_intensity else 0.0
            if not (finite(x) and finite(yv) and finite(z) and finite(intensity)):
                continue
            if not (x or yv or z) or max(abs(x), abs(yv), abs(z), abs(intensity)) > 3.4e38:
                continue
            # The four optical origins are repeated many thousands of times on
            # missing returns. Deduplication keeps one copy of any exact XYZ.
            key = (x, yv, z)
            if key in seen:
                continue
            seen.add(key)
            points.append((x,yv,z,intensity))
    if not points:
        raise ValueError("本帧无有效点")
    n = min(MAX_CLOUD, len(points))
    out = bytearray(n*16)
    store = struct.Struct("<4f").pack_into
    for i in range(n):
        store(out, 16*i, *points[(i*len(points))//n])
    meta = dict(seq=seq, stamp_ns=secs*10**9 + ns, frame=frame, points=width*height,
                unique=len(points), sent=n, has_intensity=with_intensity)
    return meta, bytes(out)


def _history_csv(key, frames):
    out = io.StringIO(newline="")
    writer = csv.writer(out)
    header = ["pc_recv_unix_ns", "ros_stamp_ns", "seq"]
    if key == "imu":
        vectors = (("xyzw", "quat", "xyzw"), ("rpy_deg", "deg", ("roll","pitch","yaw")),
                   ("omega_rad_s", "omega_rad_s", "xyz"), ("acc_m_s2", "acc_m_s2", "xyz"))
        flags = ["orientation_available", "omega_available", "acc_available"]
        writer.writerow(header + [f"{unit}_{axis}" for _,unit,axes in vectors for axis in axes] + flags)
        for _, pc, d in frames:
            row = [pc, d["stamp_ns"], d["seq"]]
            for field, _, axes in vectors:
                row.extend(d.get(field) or [""] * len(axes))
            writer.writerow(row + [d.get(flag) for flag in flags])
    else:
        names = list(dict.fromkeys(name for _,_,d in frames for name in d["name"]))
        columns = (("position", "rad"), ("velocity", "rad_s"), ("effort", "Nm"))
        writer.writerow(header + [f"{field}_{name}_{unit}" for field,unit in columns for name in names])
        for _, pc, d in frames:
            row = [pc, d["stamp_ns"], d["seq"]]
            for field,_ in columns:
                values = dict(zip(d["name"], d[field]))
                row.extend(values.get(name) for name in names)
            writer.writerow(row)
    return out.getvalue().encode("utf-8")


class StepVelocity:
    """Signed body velocity while stepping, using the source clock, not UI polls."""
    WINDOW = .96

    def __init__(self):
        self.samples = collections.deque(maxlen=800)

    def add(self, obj, recv):
        stamp = obj.get("stamp_ns")
        if obj.get("child_frame") != "base_link" or type(stamp) is not int or stamp <= 0:
            self.samples.clear()
            return
        t = stamp * 1e-9
        q = self.samples
        if q and (not 0 < t-q[-1][0] < .10 or not 0 <= recv-q[-1][1] < .15):
            q.clear()
        q.append((t, recv, *obj["linear"][:2], obj["angular"][2]))
        while len(q) > 1 and q[1][0] <= t-self.WINDOW:
            q.popleft()

    def value(self):
        q = self.samples
        if len(q) < 20 or q[-1][0]-q[0][0] < self.WINDOW-.001:
            return None
        # A triangular window suppresses alternating footfall motion. Weight by
        # source time so a batch of ROS messages does not skew the estimate.
        end = q[-1][0]
        prev = end-self.WINDOW
        total = x = y = z = 0.
        for t, _, vx, vy, wz in q:
            if t <= prev:
                continue
            age = end-(t+prev)/2
            w = min(age, self.WINDOW-age) * (t-prev)
            total += w
            x += vx*w
            y += vy*w
            z += wz*w
            prev = t
        return (x/total, y/total, z/total) if total > 0 else None


class SensorHub:
    """One shared subscription per topic for all local HTTP clients."""

    def __init__(self, local_ip=PC_IP, lidar_hz=2.5):
        if isinstance(lidar_hz, bool) or lidar_hz not in LIDAR_RATES:
            raise ValueError("不支持的点云读取频率")
        self.local_ip = local_ip
        self._lidar_hz = lidar_hz
        self._stopped = threading.Event()
        self._enabled = dict(imu=True, joints=True)
        self._changed = {k: threading.Event() for k in self._enabled}
        self._history = {k: collections.deque(maxlen=HISTORY_LIMIT) for k in self._enabled}
        self._events = {}
        self._seq_reset = {}
        self._step_velocity = StepVelocity()
        self._lidar_change = threading.Event()
        self._lock = threading.RLock()
        self._directory = threading.Lock()
        self._expires = 0
        self._nodes = {}
        self._catalog = None
        self._failed = ""
        self._threads = []
        self._sockets = {}
        self._cloud = b""
        self._samples = {}
        for key in TOPICS:
            self._samples[key] = dict(data=None,count=0,recv=None,error=None,
                times=collections.deque(maxlen=500), publisher=None, connected=False)

    def start(self):
        with self._lock:
            if self._stopped.is_set():
                raise RuntimeError("请重新创建 SensorHub")
            if self._threads:
                return
            for key in TOPICS:
                t = threading.Thread(target=self._subscribe, args=(key,), name=f"X30-{key}", daemon=True)
                self._threads.append(t)
                t.start()

    def stop(self):
        self._stopped.set()
        self._lidar_change.set()
        with self._lock:
            for key, event in self._changed.items():
                self._history[key].clear()
                event.set()
            for s in list(self._sockets.values()):
                with contextlib.suppress(OSError):
                    s.shutdown(socket.SHUT_RDWR)
                s.close()
            self._cloud = b""
        deadline = time.monotonic()+.6
        for t in self._threads:
            t.join(max(0, deadline-time.monotonic()))

    def set_stream(self, key, enabled):
        if key not in ("imu", "joints") or type(enabled) is not bool:
            raise ValueError("仅支持 imu 或 joints，开关必须为布尔值")
        with self._lock:
            if self._enabled[key] != enabled:
                self._enabled[key] = enabled
                self._changed[key].set()
                self._history[key].clear()
                self._samples[key].update(recv=None, data=None, error=None, connected=False, count=0)
                self._samples[key]["times"].clear()
                sock = self._sockets.get(key)
                if sock is not None:
                    with contextlib.suppress(OSError):
                        sock.shutdown(socket.SHUT_RDWR)
                    sock.close()
        return enabled

    def history_zip(self):
        # Copy references only. No CSV formatting or compression under the receive lock.
        with self._lock:
            cutoff = time.monotonic()-HISTORY_SECONDS
            snapshot = {key: tuple(frames) for key, frames in self._history.items()}
        recent = {key: [f for f in frames if f[0] >= cutoff] for key, frames in snapshot.items()}
        if not any(recent.values()):
            return b""
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
            for key, frames in recent.items():
                archive.writestr(key + ".csv", _history_csv(key, frames))
        return buf.getvalue()

    def set_lidar_hz(self, hz):
        if isinstance(hz, bool) or hz not in LIDAR_RATES:
            raise ValueError("雷达读取频率可选 0、1、2.5、5、10 Hz")
        with self._lock:
            if self._lidar_hz == hz:
                return hz
            self._lidar_hz = hz
            self._samples["lidar"]["times"].clear()
            self._lidar_change.set()
            if not hz:
                self._cloud = b""
                self._samples["lidar"].update(recv=None, data=None, error=None)
            s = self._sockets.get("lidar")
            if s:
                with contextlib.suppress(OSError):
                    s.shutdown(socket.SHUT_RDWR)
        return hz

    def _live(self, key, sample, now):
        if self._stopped.is_set() or sample["recv"] is None or sample["error"]:
            return False
        ttl = TOPICS[key][2]
        if key == "lidar":
            if not self._lidar_hz:
                return False
            ttl = max(.85, 2.2/self._lidar_hz)
        return now-sample["recv"] < ttl

    def snapshot(self):
        result = {}
        with self._lock:
            now = time.monotonic()
            for key, s in self._samples.items():
                live = self._live(key, s, now)
                times = s["times"]
                # Wait for a meaningful interval before estimating the receive
                # rate. OS packet batching can deliver many messages at once.
                interval = times[-1]-times[0] if len(times) > 1 else 0
                hz = (len(times)-1) / interval if live and interval > .15 else 0
                age = int((now-s["recv"])*1000) if s["recv"] is not None else None
                result[key] = dict(online=live, age_ms=age, hz=round(hz,1), count=s["count"],
                    error=s["error"], host=HOST, topic=s.get("topic", TOPICS[key][0]), type=TOPICS[key][1],
                    publisher=s["publisher"], connected=s["connected"] and not self._stopped.is_set(),
                    data=s["data"] if live else None)
                if key in self._events:
                    value, stamp, pc_ms = self._events[key]
                    result[key]["last_event"] = dict(value=value, pc_ms=pc_ms,
                        age_ms=max(0, int((now-stamp)*1000)))
            result["lidar"]["target_hz"] = self._lidar_hz
            result["odom"]["step_velocity"] = (self._step_velocity.value()
                if result["odom"]["online"] and result["state"]["online"]
                and result["state"]["data"].get("value") == 4 else None)
            for key, enabled in self._enabled.items():
                result[key]["enabled"] = enabled
                frames = self._history[key]
                gaps = None
                if (result[key]["online"] and len(frames) > 1
                        and frames[0][0] > self._seq_reset.get(key, -1)):
                    first, last = frames[0][2].get("seq"), frames[-1][2].get("seq")
                    if type(first) is int and type(last) is int:
                        missing = ((last-first) & 0xffffffff) + 1 - len(frames)
                        if 0 <= missing < 10*HISTORY_LIMIT:
                            gaps = missing
                result[key]["seq_gaps"] = gaps
        return result

    def cloud(self):
        with self._lock:
            if self._live("lidar", self._samples["lidar"], time.monotonic()):
                return self._cloud
            return b""

    def _query(self, port, method, *args):
        if self._stopped.is_set():
            raise EOFError("已停止")
        return _rpc(self.local_ip, port, method, *args)

    def _lookup(self, key):
        with self._directory:
            if self._stopped.is_set():
                raise EOFError("已停止")
            if time.monotonic() > self._expires:
                try:
                    topics = dict(self._query(MASTER, "getPublishedTopics", ""))
                    pubs = dict(self._query(MASTER, "getSystemState")[0])
                    self._catalog = topics, pubs
                    self._nodes.clear()
                    self._expires = time.monotonic()+12
                except Exception as exc:
                    self._catalog = None
                    self._expires = time.monotonic()+2
                    self._failed = str(exc)
            if self._catalog is None:
                raise ValueError("ROS Master 未连接：" + self._failed)
            topic, publisher = _resolve_source(key, *self._catalog)
            if publisher not in self._nodes:
                addr = urlsplit(self._query(MASTER, "lookupNode", publisher))
                if addr.scheme != "http":
                    raise ValueError("ROS 节点 URI 异常")
                self._nodes[publisher] = _port(addr.hostname, addr.port)
            node_port = self._nodes[publisher]
        proto, host, port = self._query(node_port, "requestTopic", topic, [["TCPROS"]])
        if proto != "TCPROS":
            raise ValueError("端点不提供 TCPROS")
        port = _port(host, port)
        with self._lock:
            self._samples[key].update(publisher=publisher, topic=topic)
        return port

    def _sample(self, key, obj, recv, cloud=None, pc_ns=None):
        with self._lock:
            if self._stopped.is_set() or (key == "lidar" and self._lidar_change.is_set()):
                return
            entry = self._samples[key]
            if key == "state" and obj.get("value") != 4:
                self._step_velocity.samples.clear()
            if key == "odom" and (self._samples["state"]["data"] or {}).get("value") == 4:
                self._step_velocity.add(obj, recv)
            if key in ("errors", "lidar_errors"):
                # A quiet event stream does not confirm clearance. Keep the
                # last event separate from current samples across reconnects.
                self._events[key] = obj["value"], recv, time.time_ns()//1_000_000
            if key in self._history:
                if not self._enabled[key] or self._changed[key].is_set():
                    return
                history = self._history[key]
                if key == "joints" and history and set(obj["name"]) != set(history[-1][2]["name"]):
                    # A changed joint set starts a new CSV schema. Reordered names
                    # are fine because each column is looked up by name.
                    history.clear()
                while history and history[0][0] < recv-HISTORY_SECONDS:
                    history.popleft()
                if history:
                    prev, seq = history[-1][2].get("seq"), obj.get("seq")
                    if (type(prev) is not int or type(seq) is not int
                            or not 0 < ((seq-prev) & 0xffffffff) <= 10*HISTORY_LIMIT):
                        self._seq_reset[key] = history[-1][0]
                history.append((recv, time.time_ns() if pc_ns is None else pc_ns, obj))
            times = entry["times"]
            times.append(recv)
            while len(times)>2 and times[-1]-times[0]>4:
                times.popleft()
            entry.update(data=obj, recv=recv, count=entry["count"]+1, error=None)
            if cloud is not None:
                self._cloud = cloud

    def _read(self, key, port, once):
        topic, kind, ttl, _ = TOPICS[key]
        is_event = key in ("errors", "lidar_errors")
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(3)
            sock.bind((self.local_ip, 0))
            with self._lock:
                if self._stopped.is_set() or (key == "lidar" and self._lidar_change.is_set()):
                    return
                if key in self._changed and self._changed[key].is_set():
                    return
                self._sockets[key] = sock
                topic = self._samples[key].get("topic", topic)
            if is_event and hasattr(socket, "SIO_KEEPALIVE_VALS"):
                # Windows: detect vanished event publishers even during long
                # periods without application data.
                with contextlib.suppress(OSError):
                    sock.ioctl(socket.SIO_KEEPALIVE_VALS, (1, 10000, 1500))
            sock.connect((HOST, port))
            reader = _handshake(sock, topic, kind)
            with self._lock:
                if key in self._changed:
                    if self._changed[key].is_set():
                        return
                    self._history[key].clear()
                self._samples[key].update(connected=True)
                if key in ("state", "odom"):
                    self._step_velocity.samples.clear()
                if is_event:
                    # A successful handshake starts a new event subscription.
                    # No prior connection error or event is current on this one.
                    self._samples[key].update(error=None, data=None, recv=None)
            sock.settimeout(max(3, ttl + 1))
            while not self._stopped.is_set():
                if is_event and not select.select([sock], [], [], 1)[0]:
                    # Event-only on this robot: silence is not proof of a zero code.
                    continue
                packet = reader.blob(32 << 20 if key == "lidar" else 1 << 20)
                recv = time.monotonic()
                if key == "lidar":
                    if once:
                        sock.close()  # limit robot-to-PC bandwidth before parsing
                    obj, points = _points(packet)
                    self._sample(key, obj, recv, points)
                else:
                    pc_ns = time.time_ns() if key in self._history else None
                    self._sample(key, _parse(kind, packet), recv, pc_ns=pc_ns)
                if once:
                    return

    def _subscribe(self, key):
        port = None
        change = self._changed.get(key)
        while not self._stopped.is_set():
            if change is not None:
                with self._lock:
                    if self._stopped.is_set():
                        return
                    enabled = self._enabled[key]
                    change.clear()
                if not enabled:
                    change.wait()
                    continue
            start = time.monotonic()
            is_lidar = key == "lidar"
            if is_lidar:
                with self._lock:
                    self._lidar_change.clear()
                    rate = self._lidar_hz
                if not rate:
                    self._lidar_change.wait(.4)
                    continue
            once = is_lidar and rate < 10
            try:
                if port is None:
                    port = self._lookup(key)
                if self._stopped.is_set():
                    return
                self._read(key, port, once)
            except Exception as exc:
                port = None
                if self._stopped.is_set():
                    return
                if is_lidar and self._lidar_change.is_set():
                    continue
                with self._lock:
                    if change is not None:
                        if change.is_set():
                            continue
                        self._history[key].clear()
                    self._samples[key]["error"] = str(exc)[:160] or type(exc).__name__
                    self._samples[key]["times"].clear()
                (change or self._stopped).wait(1.8)
            finally:
                with self._lock:
                    self._sockets.pop(key, None)
                    self._samples[key]["connected"] = False
            if once and not self._stopped.is_set():
                self._lidar_change.wait(max(0, 1/rate-(time.monotonic()-start)))
