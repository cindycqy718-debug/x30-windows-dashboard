"""Read one existing ROS 1 publisher via XML-RPC and TCPROS. No registration or publication."""
import math
import socket
import struct
import time
import xmlrpc.client as rpc
from urllib.parse import urlsplit

CALLER = "/x30_pc_reader"
SCALARS = {"std_msgs/" + k:v for k, v in {
    "UInt8":"B", "Int8":"b", "UInt32":"I", "Int32":"i", "Float32":"f",
    "Float64":"d", "Bool":"?", "UInt16":"H", "Int16":"h", "UInt64":"Q", "Int64":"q"}.items()}


def pack(data):
    return struct.pack("<I", len(data)) + data


class Reader:
    def __init__(self, read):
        self.read = read

    def numbers(self, fmt):
        fmt = "<" + fmt
        return struct.unpack(fmt, self.read(struct.calcsize(fmt)))

    def length(self, limit=1048576):
        n, = self.numbers("I")
        if n > limit:
            raise ValueError("数据过长")
        return n

    def blob(self, limit=1048576):
        n = self.length(limit)
        b = self.read(n)
        if len(b) != n:
            raise ValueError("ROS 数据截断")
        return b

    def string(self):
        return self.blob().decode()


def buffer(raw):
    from io import BytesIO
    return Reader(BytesIO(raw).read)


def cloud_xyz(r, path):
    height, width = r.numbers("II")
    fields = {}
    for _ in range(r.length(256)):
        name = r.string()
        fields[name] = r.numbers("IBI")
    order = ">" if r.numbers("B")[0] else "<"
    step, stride = r.numbers("II")
    raw = r.blob(32 << 20)
    r.numbers("B")
    if not height or not width or stride < width*step or len(raw) != height*stride:
        raise ValueError("点云为空或行宽不匹配")
    coords = []
    for key in "xyz":
        offset, typ, count = fields.get(key, (0,0,0))
        if typ not in (7,8) or count != 1:
            raise ValueError("只支持浮点 XYZ 坐标")
        field = struct.Struct(order + ("f" if typ == 7 else "d"))
        if offset + field.size > step:
            raise ValueError("点云字段越界")
        coords.append((field, offset))
    meta = dict(width=width, height=height, fields=list(fields))
    if path:
        points = bytearray()
        for y in range(height):
            for i in range(y*stride, y*stride + width*step, step):
                xyz = [f.unpack_from(raw, i+off)[0] for f,off in coords]
                if all(math.isfinite(v) and abs(v)<3.4e38 for v in xyz):
                    points.extend(struct.pack("<3f", *xyz))
        n = len(points)//12
        if not n:
            raise ValueError("没有有效 XYZ 点")
        with open(path, "xb") as f:
            f.write(("VERSION 0.7\nFIELDS x y z\nSIZE 4 4 4\nTYPE F F F\nCOUNT 1 1 1\n"
                     f"WIDTH {n}\nHEIGHT 1\nVIEWPOINT 0 0 0 1 0 0 0\nPOINTS {n}\nDATA binary\n").encode())
            f.write(points)
        meta["points_saved"] = n
    return meta


def parse(kind, raw, pcd=None):
    r = buffer(raw)
    if kind in SCALARS:
        return {"value":struct.unpack("<" + SCALARS[kind], raw)[0]}
    if kind == "geometry_msgs/Twist":
        return {"linear":r.numbers("3d"), "angular":r.numbers("3d")}
    seq, secs, ns = r.numbers("III")
    obj = dict(seq=seq, stamp_ns=secs*10**9 + ns, frame=r.string())
    if kind == "sensor_msgs/PointCloud2":
        obj.update(cloud_xyz(r, pcd))
    elif kind == "sensor_msgs/Imu":
        obj["xyzw"] = r.numbers("4d")
        obj["orientation_available"] = r.numbers("9d")[0] != -1
        obj["omega_rad_s"] = r.numbers("3d")
        obj["omega_available"] = r.numbers("9d")[0] != -1
        obj["acc_m_s2"] = r.numbers("3d")
        obj["acc_available"] = r.numbers("9d")[0] != -1
    elif kind == "sensor_msgs/JointState":
        obj["name"] = [r.string() for _ in range(r.length(256))]
        for k in ("position", "velocity", "effort"):
            obj[k] = r.numbers(str(r.length(256)) + "d")
    elif kind == "nav_msgs/Odometry":
        obj["child_frame"] = r.string()
        obj["xyz"] = r.numbers("3d")
        obj["xyzw"] = r.numbers("4d")
        r.numbers("36d")
        obj["linear"] = r.numbers("3d")
        obj["angular"] = r.numbers("3d")
        r.numbers("36d")
    else:
        raise ValueError(f"未支持的消息类型 {kind}")
    return obj


def call(uri, method, *params):
    with rpc.ServerProxy(uri) as proxy:
        status, why, result = getattr(proxy, method)(CALLER, *params)
    if status != 1:
        raise ValueError(str(why))
    return result


def local_peer(host, port, allowed):
    addr = socket.gethostbyname(host)
    if addr not in allowed or not 1 <= port <= 65535:
        raise ValueError(f"发布节点地址 {host}:{port} 不在指定主机和已知 X30 主机范围，请在机端核对")
    return addr, port


def read_ros(host, topic, count, pcd=None):
    master = f"http://{host}:11311/"
    allowed = {socket.gethostbyname(host), "192.168.1.103", "192.168.1.105", "192.168.1.106"}
    topics = dict(call(master, "getPublishedTopics", ""))
    if pcd and (topics.get(topic) != "sensor_msgs/PointCloud2" or count != 1):
        raise ValueError("--pcd 仅支持单帧 sensor_msgs/PointCloud2")
    if not topic:
        for name, msg in sorted(topics.items()):
            yield dict(topic=name, type=msg)
        return
    kind = topics.get(topic)
    if not kind:
        raise ValueError("此主机没有该发布话题，请先列话题")
    if kind not in SCALARS and kind not in ("sensor_msgs/Imu", "sensor_msgs/JointState",
                                              "nav_msgs/Odometry", "geometry_msgs/Twist", "sensor_msgs/PointCloud2"):
        raise ValueError(f"{kind} 请使用 ROS 环境读取")
    pubs = dict(call(master, "getSystemState")[0]).get(topic, [])
    if len(pubs) != 1:
        raise ValueError(f"需要单一发布者，实际为 {pubs}，请先在机端核对")
    node = urlsplit(call(master, "lookupNode", pubs[0]))
    if node.scheme != "http" or not node.hostname or not node.port:
        raise ValueError("ROS 节点 URI 无效")
    ip, port = local_peer(node.hostname, node.port, allowed)
    proto, peer, port = call(f"http://{ip}:{port}/", "requestTopic", topic, [["TCPROS"]])
    if proto != "TCPROS":
        raise ValueError("需要 TCPROS")
    fields = ["callerid="+CALLER, "type="+kind, "topic="+topic, "md5sum=*", "tcp_nodelay=1"]
    with socket.create_connection(local_peer(peer, port, allowed), timeout=4) as s:
        from x30 import exact
        s.sendall(pack(b"".join(pack(k.encode()) for k in fields)))
        r = Reader(lambda n:exact(s, n))
        header = buffer(r.blob())
        meta = {}
        while True:
            prefix = header.read(4)
            if not prefix:
                break
            k, v = header.read(struct.unpack("<I", prefix)[0]).decode().split("=", 1)
            meta[k] = v
        if "error" in meta or meta.get("type") != kind:
            raise ValueError(meta.get("error", "ROS 消息类型不一致"))
        for _ in range(count):
            payload = r.blob(32 << 20)
            yield dict(pc_ns=time.time_ns(), topic=topic, publisher=pubs[0], data=parse(kind, payload, pcd))
