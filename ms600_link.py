"""MS600 Windows reader. Run manually, with verified site settings."""
import http.client
import json
import re
import socket
import struct
import subprocess
import sys
import threading
import time

from x30_settings import PC_IP
from ms600_reader import serial, unpack_round, poll6
from ms600_relay import BAUDS, SOURCES, DESTINATION, _check
from serial.tools import list_ports

HOST, PORT = "127.0.0.1", 8765
ORIGIN = f"http://{HOST}:{PORT}"
RELAY = "ms600-x30.pyz"


class Feed:
    def __init__(self, network):
        self.network = network
        self.token = re.search(rb'name="x30" content="([^"]+)"', self._call("/"))[1].decode()
        self.before()
        self.last = -1
        self.last_ok = None

    def _call(self, path, payload=None):
        c = http.client.HTTPConnection(HOST,PORT,timeout=3)
        try:
            if payload is None:
                c.request("GET", path)
            else:
                c.request("POST",path,json.dumps(payload),{"X-X30":self.token,
                          "Origin":ORIGIN,"Content-Type":"application/json"})
            r = c.getresponse()
            if r.status != 200:
                raise ValueError("看板已更新或请求失败，请重开采集工具")
            return r.read()
        finally:
            c.close()

    def before(self):
        s = json.loads(self._call("/api/status"))
        if self.network and not s["direct"]:
            raise ValueError("请先检查 机器人网卡 和机器狗热点")
        if s["motion"]["armed"] or s["motion"]["pending"]:
            raise ValueError("请在未使能状态配置气体采集")
        if s.get("gas",{}).get("online"):
            raise ValueError("已有气体数据源，请勿重复轮询")

    def deliver(self, packet, source):
        sample = unpack_round(packet)
        if sample["seq"] <= self.last:
            if self.last_ok is not None and time.monotonic()-self.last_ok >= 6:
                raise ValueError("轮次已回退，请核实转发端是否重启，并重开本机接收工具")
            return False
        if not json.loads(self._call("/api/ms600",dict(packet=packet.hex(),source=source)))["ok"]:
            raise ValueError("连接已变化或已有采集源，已停止")
        self.last = sample["seq"]
        self.last_ok = time.monotonic()
        fields = ["%s %s %s %s" % (x["name"] or ("CH%d" % x["channel"]),
                  "—" if x["value"] is None else format(x["value"],".%df"%x["decimals"]),
                  x["unit"],x["alarm_text"]) for x in sample["channels"]]
        print(time.strftime("%H:%M:%S")," | ".join(fields), flush=True)
        return True


def number(prompt):
    raw = input(prompt).strip()
    if not raw.isascii() or not raw.isdecimal():
        raise ValueError("请输入实际整数参数")
    return int(raw)


def settings():
    baud = number("仪器实际波特率 > ")
    address = number("Modbus 从站地址（十进制）> ")
    if baud not in BAUDS or not 1 <= address <= 247:
        raise ValueError("参数超出支持范围")
    return baud,address


def confirm():
    if input("已核实检测仪、参数和串口空闲，没有其他主站。输入 YES 才开始读数 > ").strip() != "YES":
        raise ValueError("已取消，未打开串口")


def local():
    available = [p for p in list_ports.comports() if not p.hwid.upper().startswith("BTH")
                 and re.fullmatch("COM[0-9]+",p.device)]
    for p in available:
        print(p.device, p.description)
    if not available:
        raise ValueError("本机未找到非蓝牙串口。机载串口请选择机载接收方式")
    port = input("专用 USB-RS485 串口名 > ").strip().upper()
    if port not in {p.device for p in available}:
        raise ValueError("请核对端口")
    baud,address = settings()
    confirm()
    feed=Feed(False)
    cancel=threading.Event()
    with serial.Serial(port,baud,timeout=.7,write_timeout=.7) as dev:
        seq=0
        while True:
            frames=poll6(dev,address,baud,cancel)
            seq+=1
            feed.deliver(b"MS6R"+struct.pack("!BI",address,seq)+b"".join(frames),"本机串口")
            time.sleep(1)


def receive(source):
    feed=Feed(True)
    with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as s:
        s.settimeout(1)
        s.bind(DESTINATION)
        print("等待工程师的只读转发工具",source,"→",DESTINATION,"，此端不会向机器人发包。")
        start=time.monotonic()
        while True:
            try:
                packet,addr=s.recvfrom(1024)
            except socket.timeout:
                if time.monotonic()-start>12:
                    print("未收到新帧。核对转发工具、地址和系统防火墙，勿关闭防火墙。")
                    start=time.monotonic()
                continue
            if addr[0]!=source or not packet.startswith(b"MS6R"):
                continue
            if feed.deliver(packet,"UDP "+source[9:]):
                start=time.monotonic()


def ssh(source, action):
    feed=Feed(True)
    user=input("机载 SSH 用户名 > ").strip()
    if not re.fullmatch("[A-Za-z_][A-Za-z0-9_.-]{0,48}",user):
        raise ValueError("用户名无效")
    port=number("SSH 端口（请向工程师确认）> ")
    if not 1 <= port <= 65535:
        raise ValueError("端口无效")
    dest=user+"@"+source
    with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as route:
        route.connect((source,port))
        if route.getsockname()[0]!=PC_IP:
            raise ValueError("当前路由未通过 X30 专用网卡")
    options=["-4","-o","ConnectTimeout=6",
             "-o","ForwardAgent=no","-o","ClearAllForwardings=yes"]
    print("首次登录请向工程师核对主机指纹。仅在 OpenSSH 提示时输入密码。")
    if action=="2":
        print("需工程师允许在该账户的主目录存放只读工具。上传会覆盖同名文件，请事先确认。")
        if input("输入 UPLOAD 将 "+RELAY+" 复制到 "+dest+" 的主目录 > ").strip()!="UPLOAD":
            return
        subprocess.run(["scp.exe",*options,"-P",str(port),RELAY,dest+":"+RELAY],check=True)
        return
    cmd=["ssh.exe","-T",*options,"-p",str(port),dest,"python3","-B","-u",RELAY]
    if action=="3":
        subprocess.run(cmd+["--list-ports"],check=True)
        print("busy=true 表示占用，partial=true 表示无法查看全部进程。此查询不会执行采集。")
        return
    device=input("已确认的检测仪设备路径 > ").strip()
    baud,address=settings()
    _check(device,baud,address,source)
    confirm()
    cmd+=["--source",source,"--port",device,"--baud",str(baud),"--address",str(address),
          "--confirm-free-port","--stdio"]
    feed.before()
    with subprocess.Popen(cmd,stdout=subprocess.PIPE) as session:
        try:
            for line in session.stdout:
                if line.startswith(b"MS600 "):
                    feed.deliver(bytes.fromhex(line[6:].decode("ascii")),"SSH "+source[9:])
            if session.wait():
                raise ValueError("机载采集已退出，请核对上面的提示")
        finally:
            if session.poll() is None:
                session.terminate()


def main():
    print("逸云天 MS600-W-6  |  先启动 X30-Monitor.cmd 并保持网页打开，Ctrl+C 结束本机程序")
    print("1   仅接收工程师在机载端启动的 UDP 转发")
    print("2   经授权复制机载只读工具（SSH）")
    print("3   SSH 查看机载 USB 串口及占用情况，不打开串口")
    print("4   从已确认的机载空闲串口采集（SSH）")
    print("5   从本机独立 USB-RS485 串口采集")
    action=input("选择 1–5，其他输入退出 > ").strip()
    if action=="5":
        return local()
    if action not in ("1","2","3","4"):
        return
    src=input("确认检测仪所在主机，输入 105 或 106 > ").strip()
    source="192.168.1."+src
    if source not in SOURCES:
        raise ValueError("主机选择不正确")
    if action=="1":
        receive(source)
    else:
        ssh(source,action)


if __name__=="__main__":
    try:
        main()
    except (ValueError,OSError,EOFError,subprocess.CalledProcessError,http.client.HTTPException) as e:
        sys.exit("已结束。"+str(e))
    except KeyboardInterrupt:
        print("采集已结束")
