"""Read-only environment payload discovery and one-shot TCPROS samples."""
import http.client
import math
import re
from x30_settings import PC_IP as SOURCE
import socket
import struct
import time
import xmlrpc.client as rpc
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from urllib.parse import urlsplit
from xml.parsers.expat import ExpatError

from ros_read import SCALARS, Reader, buffer, pack

HOSTS = ("192.168.1.105", "192.168.1.106")
MASTER = 11311
CALLER = "/x30_pc_environment"
UNITS = {"sensor_msgs/Temperature": "°C", "sensor_msgs/RelativeHumidity": "%",
         "sensor_msgs/FluidPressure": "Pa"}
GAS = re.compile(r"(?:^|_)(?:gas(?:es|sensor|detector|data|monitor)?|t?voc[s]?|co2?|co2eq|"
                 r"ch4|h2s|nh3|so2|no2?|o2|h2|lel|methane|oxygen|ozone|o3|hcho|"
                 r"formaldehyde|combustible|toxic)(?:_|$)|气体|甲烷|有害气|氧气|一氧化碳|二氧化碳")
ENV = re.compile(r"(?:^|_)(?:env|environment(?:al)?|ambient|weather|temperature|temp|"
                 r"humidity|humid|pressure|baro(?:meter|metric)?|atmospheric|airquality|aqi|"
                 r"air_quality|pm(?:2_?5|10)|bme(?:280|680)|sht\d+)(?:_|$)|环境|温湿度|气压|湿度")
INTERNAL = re.compile(r"(?:^|_)(?:battery|bms|batt|cell|motor|joint|driver|drive|cpu|gpu|soc|"
                      r"imu|lidar|livox|camera|board|internal|core|chassis|actuator|servo|"
                      r"motion|system|thermal|fan|disk|jetson|mcu|device_temp)(?:_|$)|电池|电机|机身|驱动器")
NON_VALUE = re.compile(r"(?:^|_)(?:status|alarm|warning|fault|error|switch|state|cmd|command|"
                       r"enable|threshold|config|calibration|diagnostics|count|power)(?:_|$)")


def _tokens(text):
    split = re.sub(r"([a-z])([A-Z])", r"\1_\2", text)
    return re.sub(r"[\W_]+", "_", split.lower()).strip("_")


def _candidate(name, kind, pubs):
    label = _tokens(name)
    if INTERNAL.search(label):
        return False
    # A generic gas-sensor driver is a valid hint; its status and actuator
    # topics are not measurements. Internal temperature publishers are excluded.
    nodes = [_tokens(p) for p in pubs]
    if NON_VALUE.search(label):
        return False
    if any(INTERNAL.search(n.removesuffix("_driver")) for n in nodes) and not GAS.search(label):
        return False
    return kind in UNITS or any(GAS.search(t) or ENV.search(t) for t in
                                [label, _tokens(kind), *nodes])


def _check(host, src):
    if src != SOURCE or host not in HOSTS:
        raise ValueError("仅允许 X30 专用网卡和 .105/.106 两台主机")


def _publisher_port(host, address, port):
    if (address not in (host, "ysc") or type(port) is not int or not 1024 <= port <= 65535
            or port in (MASTER, 30000, 43893, 43899)):
        raise ValueError("发布地址不在本机 ROS 节点范围内")
    return port


def _timeout(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("环境数据读取超时")
    return min(remaining, 1.6)


def _call(host, src, deadline, port, method, *args):
    _check(host, src)
    allowed = ("getPublishedTopics", "getSystemState", "lookupNode") if port == MASTER else ("requestTopic",)
    if method not in allowed:
        raise ValueError("仅支持 ROS 查询和只读订阅")
    data = rpc.dumps((CALLER, *args), methodname=method).encode()
    try:
        with closing(http.client.HTTPConnection(host, port, timeout=_timeout(deadline),
                                               source_address=(src, 0))) as conn:
            conn.request("POST", "/", data, {"Content-Type": "text/xml"})
            response = conn.getresponse()
            if response.status != 200:
                raise ValueError(f"ROS XML-RPC HTTP {response.status}")
            raw = response.read((1 << 20) + 1)
            if len(raw) > 1 << 20:
                raise ValueError("ROS 索引过大")
            code, _, value = rpc.loads(raw)[0][0]
    except (rpc.Error, http.client.HTTPException, ExpatError, TypeError, IndexError) as e:
        raise ValueError("ROS 查询响应异常") from e
    if code != 1:
        raise ValueError("ROS 节点拒绝查询")
    return value


def _topics(host, src, deadline):
    kinds = _call(host, src, deadline, MASTER, "getPublishedTopics", "")
    state = _call(host, src, deadline, MASTER, "getSystemState")
    if not isinstance(state, list) or len(state) != 3 or not isinstance(kinds, list):
        raise ValueError("ROS 主机返回的目录不完整")
    rows = []
    try:
        publishers = dict(state[0])
        for name, kind in kinds:
            nodes = publishers.get(name, [])
            if (not isinstance(name, str) or not isinstance(kind, str) or not isinstance(nodes, list)
                    or not all(isinstance(n, str) for n in nodes)):
                raise ValueError("ROS 话题格式错误")
            rows.append(dict(name=name, type=kind, publishers=nodes,
                             environment=_candidate(name, kind, nodes)))
    except (TypeError, KeyError) as e:
        raise ValueError("ROS 目录格式错误") from e
    return sorted(rows, key=lambda row: row["name"])


def catalog(src=SOURCE):
    _check(HOSTS[0], src)

    def collect(host):
        try:
            return dict(host=host, error="", topics=_topics(host, src, time.monotonic()+2.8))
        except (OSError, ValueError) as e:
            return dict(host=host, error=str(e)[:160] or "ROS 主机无响应", topics=[])

    with ThreadPoolExecutor(max_workers=2) as pool:
        hosts = list(pool.map(collect, HOSTS))
    return dict(hosts=hosts, pc_ms=time.time_ns()//1000000)


def _decode(kind, raw):
    if kind in UNITS:
        # ROS Header (sequence, stamp, frame_id), measurement, variance.
        if len(raw) < 32 or len(raw) != 32 + struct.unpack_from("<I", raw, 12)[0]:
            raise ValueError("标准环境消息长度不符")
        value, = struct.unpack_from("<d", raw, len(raw)-16)
        unit = UNITS[kind]
        if unit == "%":
            if not 0 <= value <= 1:
                raise ValueError("相对湿度超出 0–1 比值范围")
            value *= 100
    else:
        value, = struct.unpack("<"+SCALARS[kind], raw)
        unit = "原值（单位未确认）"
    if not math.isfinite(value):
        raise ValueError("环境测量值无效")
    return dict(value=value, unit=unit, pc_ms=time.time_ns()//1000000)


def _read(sock, deadline, name, kind):
    def exact(size):
        data = bytearray()
        while len(data) < size:
            sock.settimeout(_timeout(deadline))
            block = sock.recv(size-len(data))
            if not block:
                raise ValueError("环境传感器消息截断")
            data.extend(block)
        return data

    fields = ["callerid="+CALLER, "topic="+name, "type="+kind, "md5sum=*", "tcp_nodelay=1"]
    sock.sendall(pack(b"".join(pack(v.encode()) for v in fields)))
    stream = Reader(exact)
    header = buffer(stream.blob(65536))
    info = {}
    while prefix := header.read(4):
        n, = struct.unpack("<I", prefix)
        field = header.read(n)
        if len(field) != n:
            raise ValueError("TCPROS 握手截断")
        key, value = field.decode().split("=", 1)
        info[key] = value
    if "error" in info or info.get("type") != kind or info.get("topic", name) != name:
        raise ValueError("发布者消息类型或话题不匹配")
    return _decode(kind, stream.blob(8192))


def sample(host, name, src=SOURCE):
    _check(host, src)
    if not isinstance(name, str) or not re.fullmatch(r"/[\w/]{1,255}", name):
        raise ValueError("请指定已发现的环境话题")
    deadline = time.monotonic()+4.5
    rows = [t for t in _topics(host, src, deadline) if t["name"] == name]
    if len(rows) != 1 or not rows[0]["environment"] or len(rows[0]["publishers"]) != 1:
        raise ValueError("需要目录中有唯一发布者的环境话题")
    kind, node = rows[0]["type"], rows[0]["publishers"][0]
    if kind not in UNITS and not (kind in SCALARS and kind != "std_msgs/Bool"
                                  and GAS.search(_tokens(name+" "+node))):
        raise ValueError("此环境话题需要匹配消息定义或核对传感器类型")
    try:
        uri = urlsplit(_call(host, src, deadline, MASTER, "lookupNode", node))
        if (uri.scheme != "http" or uri.username is not None or uri.path not in ("", "/")
                or uri.query or uri.fragment):
            raise ValueError("ROS 节点 URI 无效")
        port = _publisher_port(host, uri.hostname, uri.port)
        proto, address, port = _call(host, src, deadline, port, "requestTopic", name, [["TCPROS"]])
        if proto != "TCPROS":
            raise ValueError("需要 TCPROS 发布者")
        port = _publisher_port(host, address, port)
        # Pin even the ysc alias to the selected numeric host, without DNS.
        with socket.create_connection((host, port), timeout=_timeout(deadline),
                                      source_address=(src, 0)) as sock:
            return _read(sock, deadline, name, kind)
    except (TypeError, AttributeError, struct.error) as e:
        raise ValueError("环境话题握手或数据格式异常") from e
