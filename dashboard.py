"""X30 local console. Windows, one robot, loopback HTTP, no external assets."""
import argparse
from datetime import datetime
from contextlib import closing
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import socket
import threading
from time import monotonic, time
from urllib.parse import urlsplit, parse_qs
import webbrowser

from camera_hub import CameraHub
from check_wlan import route, connect_wifi
from guide_log import ready_usb
from x30_settings import ADAPTER, SSID, PC_IP
from motion import MotionHub
from manual import ManualHub
from posture import Posture
from telemetry import overview, nav_errors
from sensor_hub import SensorHub, StepVelocity
import x30
import payloads
import ms600_udp
from ms600_reader import unpack_round

WEB = Path(__file__).resolve().with_name("web")
HOST = "127.0.0.1"
PORT = 8765
PERIOD = {"state": .20, "task": .8, "obstacle": .8, "battery": 2, "motors": 2}
MAX_AGE = {"state": .8, "task": 2.2, "obstacle": 2.2, "battery": 5, "motors": 5}
FILES = {"index.html": "text/html; charset=utf-8", "style.css": "text/css",
         "app.js": "text/javascript", "cloud.js": "text/javascript", "icons.svg": "image/svg+xml"}
ORIGIN = f"http://{HOST}:{PORT}"
KEYBOARD_PROFILE = "unified-keys-v3"


def controller_history(root):
    """Show historical evidence without using it to authorise actions."""
    try:
        path = max(root.glob("X30-motion-report-????????-??????.json"), default=None)
        if not path or path.stat().st_size>150000:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data,dict) or not data.get("time") or not data.get("by_request"):
            return None
        lines = data["by_request"][-1]
        hit = next((l for l in reversed(lines) if "Received stand up or sit down command" in l and "0x21010202" in l),None)
        if not hit:
            return None
        errors = [l for l in lines if "[State Error]" in l and "wifi connect: 0," in l]
        def stamp(line):
            return datetime.strptime(line[1:20],"%Y-%m-%d %H:%M:%S")
        when = stamp(hit)
        nearby = any(abs((stamp(l)-when).total_seconds()) <= 3 for l in errors)
        client = int.from_bytes(socket.inet_aton(PC_IP), "little")
        cleaned = next((l[1:20] for l in reversed(data.get("link_events",[]))
                        if f"clean unactivated ip 0x{client:08x}" in l.lower()),None)
        return dict(checked=str(data["time"])[:19],received=str(when),
                    client_cleanup=cleaned,wifi_error_near_request=nearby)
    except (ValueError,TypeError,OSError,IndexError,KeyError,RecursionError):
        return None


def direct():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            for host in (x30.VISION, x30.NAV, x30.MOTION):
                s.connect((host, 30000))
                if s.getsockname()[0] != PC_IP:
                    return False
        return True
    except OSError:
        return False


class Console:
    def __init__(self, read_only=False, posture_only=False, client_profile=False, tcp_posture=False,
                 gamepad=False):
        self.read_only = read_only
        self.posture_only = posture_only and not read_only
        self.camera = CameraHub()
        self.sensors = SensorHub()
        self.gamepad = gamepad and not (read_only or posture_only)
        self.motion = MotionHub(feedback=lambda: self.sensors.snapshot())
        self.manual = ManualHub(lambda: self.sensors.snapshot(), posture_only=self.posture_only,
                                client_profile=client_profile and self.posture_only)
        self.tcp_pose = Posture(self) if tcp_posture and self.posture_only else None
        # The existing confirmed, single-shot posture path remains available
        # before the operator enables the directional controls.
        self.quick_pose = Posture(self) if self.gamepad else None
        self.control_epoch = 0
        self.channel = "tcp" if self.tcp_pose or self.gamepad else "udp"
        self.lock = threading.RLock()
        self.exit = threading.Event()
        self.token = secrets.token_urlsafe(32)
        self.last_view = monotonic()
        self.usb = None
        self.network = f"正在检查 {ADAPTER} 和 X30 热点"
        self.nav = {}
        self.problem = ""
        self.lidar_hz = 2.5
        self.streams = {"imu": True, "joints": True, "camera": True}
        self.exporting = threading.Lock()
        self.inspecting = threading.Lock()
        self.generation = 0
        self.gas = None
        self.gas_issue = ""
        self.gas_retry = 0
        self.gas_started = monotonic()
        self.recent_alarm = None
        self.host_report = None

    def start(self):
        if not self.read_only:
            if not self.posture_only:
                self.motion.start()
            if not self.tcp_pose:
                self.manual.start()
        self.workers = [threading.Thread(target=f, daemon=True) for f in (self.network_loop, self.nav_loop, self.gas_loop)]
        for worker in self.workers:
            worker.start()

    def stop(self):
        self.exit.set()
        self.motion.stop()
        self.manual.stop()
        for worker in self.workers:
            worker.join(1)
        self.sensors.stop()
        self.camera.stop()

    def network_loop(self):
        while not self.exit.is_set():
            active = monotonic() - self.last_view < 25
            if active and self.posture_only and not self.tcp_pose:
                self.host_report = controller_history(WEB.parent)
            r = None
            why = "网页已离开，采集休眠"
            if active:
                try:
                    result = route()
                    if ready_usb(result) and result.get("idx") and direct():
                        r = result
                        why = SSID
                    else:
                        why = f"请检查 {ADAPTER} 是否连接 {SSID}，静态地址 {PC_IP}/24，无默认网关"
                except Exception as exc:
                    why = str(exc)[:180]
            if self.exit.is_set():
                return
            idx = r["idx"] if r else 0
            with self.lock:
                previous = (self.usb or {}).get("idx", 0)
                self.network = why
                self.usb = r
                self.motion.route(bool(r), idx)
                self.manual.route(bool(r), idx)
                if self.tcp_pose:
                    self.tcp_pose.route(idx)
                if self.quick_pose:
                    self.quick_pose.route(idx)
                if previous != idx:
                    # Retain the operator's selected channel, never its lease.
                    self.generation += 1
                    self.gas = None
                    self.gas_issue = ""
                    self.gas_retry = 0
                    self.gas_started = monotonic()
                    self.recent_alarm = None
                    self.nav.clear()
                    self.problem = ""
            if previous != idx:
                if previous:
                    self.sensors.stop()
                    self.camera.stop()
                if r and not self.exit.is_set():
                    with self.lock:
                        self.sensors = SensorHub(lidar_hz=self.lidar_hz)
                        for key in ("imu", "joints"):
                            if not self.streams[key]:
                                self.sensors.set_stream(key, False)
                        self.sensors.start()
                        if self.streams["camera"]:
                            self.camera.start()
            self.exit.wait(5 if active else 1)

    def nav_loop(self):
        seq = 0
        while not self.exit.is_set():
            r, gen = self.usb, self.generation
            if not r:
                self.exit.wait(.1)
                continue
            kind = "state"
            try:
                with connect_wifi(r["src"], r["idx"]) as sock:
                    sock.settimeout(.85)
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    base = monotonic()
                    due = {k: base + i*.075 for i, k in enumerate(PERIOD)}
                    while self.generation == gen:
                        kind = min(due, key=due.get)
                        if self.exit.wait(max(0, due[kind]-monotonic())) or self.generation != gen:
                            break
                        stamp = monotonic()
                        seq = (seq+1) & 65535
                        sock.sendall(x30.request(kind, seq))
                        data = x30.reply(sock, kind, seq)
                        elapsed = monotonic()-stamp
                        due[kind] = max(due[kind]+PERIOD[kind], stamp+PERIOD[kind]*.8)
                        with self.lock:
                            if gen != self.generation or self.exit.is_set():
                                break
                            self.nav[kind] = (stamp, round(elapsed*1000, 1), data)
                            # Only the original, validated navigation feedback is
                            # eligible for the navigation controller's interlocks.
                            invalid = nav_errors({kind:data})
                            self.motion.update(kind, None if kind in invalid else data["items"], stamp)
                            self.problem = ""
            except Exception as exc:
                with self.lock:
                    if self.generation == gen and not self.exit.is_set():
                        self.nav.clear()
                        self.problem = str(exc)[:160]
                        self.motion.update(kind, None)
                self.exit.wait(.5)

    def snapshot(self):
        with self.lock:
            self.last_view = now = monotonic()
            nav = {}
            for k, (stamp, ms, obj) in self.nav.items():
                if 0 <= now-stamp < MAX_AGE[k]:
                    nav[k] = {**obj, "age_ms": max(0, round((now-stamp)*1000-ms)), "rtt_ms": ms}
            ros = self.sensors.snapshot()
            display = overview(nav,ros)
            motion = self.control_status()
            if self.channel=="tcp" and not self.tcp_pose and display["invalid"] and self.usb:
                motion.update(ready=False,reason="导航本体反馈无效 · TCP 已锁定")
                motion["allowed"] = [a for a in motion["allowed"] if a in ("disarm","stop","estop")]
            return dict(nav=nav, adapter=ADAPTER, pc_ip=PC_IP, network=self.network, direct=bool(self.usb), problem=self.problem,
                        ros=ros, overview=display, camera={**self.camera.snapshot(), "enabled": self.streams["camera"]},
                        motion=motion, pc_ms=round(time()*1000), session=self.generation,
                        gas=self.gas_status(now), controller_history=self.host_report)

    def gas_loop(self):
        # gas_client already polls the MS600. Its UDP reply may be a burst of
        # several samples. Keep one source port and read between requests.
        while not self.exit.is_set():
            with self.lock:
                route_now, gen = self.usb, self.generation
                other = (self.gas and self.gas[1]["source"] != ms600_udp.LABEL
                         and monotonic()-self.gas[0] < 6)
            if not route_now or other:
                self.exit.wait(.35)
                continue
            try:
                with ms600_udp.open_feed(route_now["src"]) as sock:
                    due, last_rx = 0, monotonic()
                    while not self.exit.is_set() and self.generation == gen:
                        if monotonic() - last_rx >= 10:
                            with self.lock:
                                if gen == self.generation:
                                    self.gas_issue = "10 秒没有有效气体数据，正在重建连接"
                                    self.gas_retry += 1
                            break
                        if monotonic() >= due:
                            sock.send(ms600_udp.READ)
                            due = monotonic()+1.0
                        try:
                            raw = sock.recv(8192)
                        except socket.timeout:
                            continue
                        try:
                            entries = ms600_udp.decode(raw, allow_partial=True)
                        except ValueError as exc:
                            with self.lock:
                                if self.generation == gen:
                                    self.gas_issue = str(exc)
                            continue
                        if not self.accept_native_gas(gen, entries):
                            break
                        last_rx = monotonic()
            except (OSError,ValueError) as exc:
                with self.lock:
                    if self.generation == gen:
                        self.gas_issue = "气体服务连接中断，正在重试"
                        self.gas_retry += 1
                self.exit.wait(2)

    def accept_native_gas(self, gen, entries):
        with self.lock:
            if not self.usb or gen != self.generation or self.exit.is_set():
                return False
            now = monotonic()
            seq = 1
            if self.gas:
                if self.gas[1]["source"] == ms600_udp.LABEL:
                    seq = self.gas[1]["seq"]+1
                elif now-self.gas[0] < 6:
                    return False
            self.gas_issue = "" if len(entries)==6 else "部分通道尚无回包，未沿用旧数值"
            alerts = [x["name"] for x in entries if x["alarm"]!=0 or x["value"] is None]
            if alerts:
                self.recent_alarm = (now, alerts)
            self.gas = now, dict(source=ms600_udp.LABEL, transport="gas_client", seq=seq,
                                 channels=entries, pc_ms=round(time()*1000))
            return True

    def gas_status(self, now):
        extra = dict(retries=self.gas_retry, waiting_s=int(max(0,now-self.gas_started)),
                     recent_alarm=self.recent_alarm[1] if self.recent_alarm and now-self.recent_alarm[0]<60 else [])
        if self.gas is None:
            return dict(online=False, channels=[], age_ms=None, issue=self.gas_issue, **extra)
        stamp, sample = self.gas
        age = max(0, int(1000*(now-stamp)))
        return dict(**sample, age_ms=age, online=True, issue=self.gas_issue, **extra) if age < 6000 else dict(
            online=False, age_ms=age, channels=[], source=sample["source"],issue=self.gas_issue, **extra)

    def receive_gas(self, obj):
        if not isinstance(obj, dict) or not isinstance(obj.get("packet"), str):
            raise ValueError("缺少气体数据帧")
        source = obj.get("source")
        if source not in ("SSH .105", "SSH .106", "UDP .105", "UDP .106", "本机串口"):
            raise ValueError("未知采集通道")
        data = unpack_round(bytes.fromhex(obj["packet"]))
        with self.lock:
            if source != "本机串口" and not self.usb:
                return dict(ok=False, message="X30 未连接")
            now = monotonic()
            if self.gas and now-self.gas[0]<6:
                prior = self.gas[1]
                if (source != prior["source"] or prior["seq"] >= data["seq"]
                        or prior["address"] != data["address"]):
                    return dict(ok=False, message="已有采集端或收到旧帧")
            self.gas_issue = ""
            self.gas = (now, dict(**data, pc_ms=round(time()*1000),source=source))
            return dict(ok=True)

    def control_status(self):
        with self.lock:
            if self.read_only:
                return dict(read_only=True, channel=self.channel, ready=False, armed=False, allowed=[],
                            pending="", direction="", expires_ms=0, tx_count=0, speed=0,
                            last="气体监测 · 只读", reason="本次只读监测，未启动运动控制")
            if self.tcp_pose:
                return self.tcp_pose.snapshot()
            control = self.manual if self.channel=="udp" else self.motion
            status = {**control.snapshot(), "channel":self.channel}
            if self.quick_pose and self.channel=="tcp":
                quick = self.quick_pose.snapshot()
                status["tx_count"] += quick["tx_count"]
                status["quick"] = quick
                quick["epoch"] = self.control_epoch
                status["keyboard"] = True
                status["step_window_ms"] = round(StepVelocity.WINDOW * 1000)
                if "lie" not in quick["allowed"] or quick["pose"] != 3 or status["pose"] != 3:
                    status["allowed"] = [a for a in status["allowed"] if a != "begin"]
                if status["armed"] or status["pending"]:
                    quick["allowed"] = []
                if quick["pending"]:
                    status.update(ready=False, pending=quick["pending"], reason=quick["reason"],
                                  allowed=[a for a in status["allowed"] if a in ("stop","estop")])
                if quick["pending"] or (quick["transition"] and not status["armed"]
                                        and not status["pending"] and self.control_epoch == quick["transition"].get("epoch")):
                    status["last"] = quick["last"]
            return status

    def _reserve_quick_pose(self, obj):
        # Called under the same lock as arm, channel selection and stop.
        current = self.motion.snapshot()
        return (self.channel == obj.get("channel") == "tcp" and not current["armed"]
                and not current["pending"] and not self.quick_pose.pending
                and type(obj.get("epoch")) is int and obj["epoch"] == self.control_epoch)

    def inspect_payloads(self, host=None, topic=None):
        with self.lock:
            current = self.control_status()
            if not self.usb or current["armed"] or current["pending"] or not direct():
                return dict(ok=False, message="请在实机已连接且未使能时检查载荷")
            generation = self.generation
        if not self.inspecting.acquire(False):
            return dict(ok=False, message="正在读取机载话题，请稍后再试")
        try:
            result = payloads.catalog() if host is None else payloads.sample(host, topic)
            with self.lock:
                if self.generation != generation or not self.usb:
                    return dict(ok=False, message="连接已变化，请重新检查")
                return dict(ok=True, session=generation, **result)
        except (OSError, ValueError, EOFError) as exc:
            return dict(ok=False, message=str(exc)[:150] or "本次未收到环境样本")
        finally:
            self.inspecting.release()

    def command(self, obj):
        action = obj.get("action")
        if action in ("lidar", "camera", "stream"):
            with self.lock:
                if not self.usb:
                    return dict(ok=False, message="未连接实机")
                motion = self.control_status()
                if motion["armed"] or motion["pending"]:
                    return dict(ok=False, message="先解除运动使能，再调整采集")
                if action == "stream":
                    key, enabled = obj.get("key"), obj.get("enabled")
                    if key not in self.streams or type(enabled) is not bool:
                        raise ValueError("无效的采集设置")
                    if self.streams[key] != enabled:
                        if key == "camera":
                            if enabled:
                                self.camera.start()
                            else:
                                old_camera, self.camera = self.camera, CameraHub()
                                threading.Thread(target=old_camera.stop, daemon=True).start()
                        else:
                            self.sensors.set_stream(key, enabled)
                        self.streams[key] = enabled
                    return dict(ok=True, message="已请求恢复采集" if enabled else "已暂停该路采集")
                if action == "camera":
                    if not self.streams["camera"]:
                        return dict(ok=False, message="请先恢复前摄采集")
                    self.camera.reconnect()
                    return dict(ok=True, message="正在重新拉取前摄视频")
                self.lidar_hz = self.sensors.set_lidar_hz(obj.get("hz"))
                return dict(ok=True, message="已更新电脑端点云订阅频率")
        if self.read_only:
            return dict(ok=False,message="只读监测中，运动控制未启动")
        if self.posture_only and action not in ("stand","lie","estop","client_open","client_tick","client_close"):
            return dict(ok=False,message="本次仅允许起立和趴下，保留紧急停止")
        if action not in ("stop", "estop", "zero", "disarm", "heartbeat","client_close") and not direct():
            return dict(ok=False, message="直连路径不可用")
        if action in ("stop", "estop") and obj.get("confirmed") is not True:
            return dict(ok=False, message="请确认实机停步或软急停操作")
        if self.tcp_pose:
            if action not in ("stand","lie","estop") or obj.get("channel")!="tcp":
                return dict(ok=False,message="仅支持本机 TCP 单次起卧和软急停")
            return self.tcp_pose.command(obj)
        if self.quick_pose and action in ("stand","lie") and obj.get("quick") is True:
            return self.quick_pose.command(obj, gate=self._reserve_quick_pose)
        with self.lock:
            if obj.get("channel") != self.channel:
                return dict(ok=False,message="通道已变更，请核对后重试")
            record_interrupt = None
            if self.quick_pose and self.quick_pose.pending:
                if action not in ("stop","estop"):
                    return dict(ok=False,message="正在等待起卧反馈，不能同时操控")
                record_interrupt = self.quick_pose.interrupt()
            if action=="channel":
                choice = obj.get("choice")
                current = self.control_status()
                if not self.usb or choice not in ("tcp","udp") or current["armed"] or current["pending"]:
                    return dict(ok=False,message="无法切换，请确认链路且先安全停止并解除使能")
                self.channel = choice
                self.control_epoch += 1
                return dict(ok=True,message="已选择电脑控制通道，未向机器狗发送动作")
            if self.channel=="udp":
                if action in ("stand","lie","client_open"):
                    row = self.nav.get("state")
                    if row and 0 <= monotonic()-row[0] < .8:
                        state = row[2]["items"]
                        if state.get("ChargeState")=="1" or state.get("OnDockState")=="1":
                            return dict(ok=False,message="机身正在充电或在桩，不能起卧")
                return self.manual.command(obj)
            if action == "begin":
                if (not self.quick_pose or obj.get("confirmed") is not True or
                        type(obj.get("epoch")) is not int or obj["epoch"] != self.control_epoch or
                        type(obj.get("session")) is not int or obj["session"] != self.generation or
                        "begin" not in self.control_status()["allowed"]):
                    return dict(ok=False, message="未开始运动，请确认力控已站稳并重新核对页面")
            result = self.motion.command(obj)
            if result.get("ok") and action in ("arm","begin","stop","estop"):
                self.control_epoch += 1
            if record_interrupt:
                record_interrupt()
            return result


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "X30"
    sys_version = ""

    def setup(self):
        super().setup()
        self.connection.settimeout(6)
        self.hub = self.server.hub

    def log_message(self, *args):
        pass

    def send(self, raw=b"", mime="application/octet-stream", status=200, headers=None):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' blob:; "
                         "style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; form-action 'none'; base-uri 'none'")
        for k, v in (headers or {}).items():
            self.send_header(k, str(v))
        self.end_headers()
        if raw:
            self.wfile.write(raw)

    def respond(self, obj, status=200):
        raw = json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
        self.send(raw, "application/json; charset=utf-8", status)

    def valid(self, write=False):
        return (self.headers.get("Host") == f"{HOST}:{PORT}"
                and self.headers.get("Sec-Fetch-Site") in (None, "same-origin", "none")
                and self.headers.get("Origin", "" if write else ORIGIN) == ORIGIN
                and (not write or (self.headers.get_content_type() == "application/json"
                    and secrets.compare_digest(self.headers.get("X-X30", ""), self.hub.token))))

    def do_GET(self):
        if not self.valid():
            return self.send(status=403)
        url = urlsplit(self.path)
        name = url.path[1:] or "index.html"
        if name in FILES and (WEB/name).is_file():
            raw = (WEB/name).read_bytes()
            if name == "index.html":
                raw = raw.replace(b"__TOKEN__", self.hub.token.encode())
            return self.send(raw, FILES[name])
        if name == "api/status":
            return self.respond(self.hub.snapshot())
        if name == "api/payloads":
            if not secrets.compare_digest(self.headers.get("X-X30", ""), self.hub.token):
                return self.send(status=403)
            params = parse_qs(url.query)
            if not params:
                return self.respond(self.hub.inspect_payloads())
            if set(params) != {"host","topic"} or len(params["topic"][0]) > 256:
                return self.send(status=400)
            return self.respond(self.hub.inspect_payloads(params["host"][0], params["topic"][0]))
        if name == "api/health":
            mode = "monitor" if self.hub.read_only else "posture" if self.hub.posture_only else "full"
            return self.send(b"x30-console-v1", "text/plain", headers={"X-X30-Mode":mode,
                "X-X30-Client":KEYBOARD_PROFILE if self.hub.gamepad else "tcp-posture" if self.hub.tcp_pose else "terminal" if self.hub.manual.client_profile else "standard"})
        if name == "api/cloud":
            points = self.hub.sensors.cloud()
            return self.send(points, status=200 if points else 204)
        if name == "api/history":
            motion = self.hub.control_status()
            if motion["armed"] or motion["pending"] or not self.hub.exporting.acquire(False):
                return self.send(status=409)
            try:
                data = self.hub.sensors.history_zip()
            finally:
                self.hub.exporting.release()
            return self.send(data, "application/zip", 200 if data else 204)
        if name == "api/frame":
            try:
                last = int(parse_qs(url.query).get("after", ["-1"])[0])
            except ValueError:
                return self.send(status=400)
            seq, jpg = self.hub.camera.wait_frame(last, .7)
            return self.send(jpg or b"", "image/jpeg", 200 if jpg else 204, {"X-Frame": seq})
        return self.send(status=404)

    def do_POST(self):
        if self.path not in ("/api/control", "/api/ms600") or not self.valid(True):
            self.close_connection = True
            # Avoid a Windows TCP reset discarding the 403 when the body
            # has already been sent in a separate packet.
            n = self.headers.get("Content-Length","")
            if n.isdecimal() and len(n) <= 4 and int(n) < 1024:
                self.rfile.read(int(n))
            return self.send(status=403)
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if not 0 < n < 1024:
                raise ValueError()
            obj = json.loads(self.rfile.read(n))
            if self.path == "/api/ms600":
                return self.respond(self.hub.receive_gas(obj))
            if not isinstance(obj, dict) or not isinstance(obj.get("action"), str):
                raise ValueError()
            result = self.hub.command(obj)
        except (ValueError, TypeError, OverflowError):
            self.close_connection = True
            return self.respond({"ok":False, "message":"请求格式不正确"}, 400)
        self.respond(result)


class Server(ThreadingHTTPServer):
    request_queue_size = 32
    # Windows SO_REUSEADDR allows a second live listener to take over the
    # same port. Keep one server, one set of subscriptions and one lease.
    allow_reuse_address = not hasattr(socket, "SO_EXCLUSIVEADDRUSE")
    allow_reuse_port = False

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def handle_error(self, request, address):
        import sys
        if not isinstance(sys.exc_info()[1], (ConnectionError, socket.timeout)):
            super().handle_error(request, address)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--verified-terminal",action="store_true",
                        help="仅适用于厂家已确认支持 PC 终端 0x21040001 心跳的固件")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--dashboard", "--gamepad", dest="gamepad", action="store_true",
                       help="实时数据看板，内含电脑手柄，默认通过 TCP 106 控制")
    modes.add_argument("--read-only", action="store_true", help="只读监测，不启动运动控制线程")
    modes.add_argument("--posture-only", action="store_true", help="仅开放现场确认的单次起立、趴下及紧急停止")
    modes.add_argument("--tcp-posture", action="store_true", help="通过导航主机分开请求起立和趴下")
    modes.add_argument("--full-control", action="store_true", help="开发用独立控制模式，默认选择 UDP")
    args = parser.parse_args()
    if not (args.gamepad or args.full_control or args.posture_only or args.tcp_posture):
        args.read_only = True
    if args.tcp_posture:
        if args.verified_terminal:
            parser.error("TCP 起卧不使用 UDP 终端")
        args.posture_only = True
    if args.verified_terminal and not args.posture_only:
        parser.error("终端会话仅限起卧客户端")
    try:
        server = Server((HOST, PORT), Handler)
    except OSError:
        with closing(http.client.HTTPConnection(HOST, PORT, timeout=2)) as client:
            client.request("GET", "/api/health")
            health = client.getresponse()
            if health.read(64) != b"x30-console-v1":
                raise RuntimeError("8765 端口已被其他程序占用")
            mode = health.getheader("X-X30-Mode")
            if not mode:
                # Older versions don't expose the mode in the health response.
                client.request("GET", "/api/status")
                state = json.loads(client.getresponse().read())["motion"]
                mode = "monitor" if state.get("read_only") else "posture" if state.get("posture_only") else "full"
            requested = "monitor" if args.read_only else "posture" if args.posture_only else "full"
            profile = KEYBOARD_PROFILE if args.gamepad else "tcp-posture" if args.tcp_posture else "terminal" if args.verified_terminal else "standard"
            if mode != requested or (health.getheader("X-X30-Client") or "standard") != profile:
                current = {"monitor":"只读监测","posture":"仅起卧","full":"完整控制"}.get(mode,"未知")
                if args.gamepad and health.getheader("X-X30-Client") in ("unified","unified-keys","unified-keys-v2"):
                    print("旧版看板仍在运行。请先停步并确认机身已停稳，再在原看板窗口按 Ctrl+C。")
                    print("关闭旧页面，再双击 X30-Posture.cmd 加载键盘版。")
                    raise SystemExit(1)
                print("8765 已有服务，当前模式为「"+current+"」。未切换模式。")
                print("先确认机器狗已安全停止。只读或仅起卧服务关闭全部看板页面后等待 45 秒，完整控制服务解除使能后在原窗口按 Ctrl+C。然后重新启动。")
                raise SystemExit(1)
        if not args.no_browser:
            webbrowser.open(ORIGIN)
        return
    with server:
        hub = server.hub = Console(read_only=args.read_only, posture_only=args.posture_only,
                                   client_profile=args.verified_terminal, tcp_posture=args.tcp_posture,
                                   gamepad=args.gamepad)
        hub.start()
        print("X30 本机看板", ORIGIN, "   结束服务请按 Ctrl+C，操作前请先停车并解除使能。", flush=True)
        try:
            if not args.no_browser:
                webbrowser.open(ORIGIN)
            if args.read_only or args.posture_only:
                server.timeout = 1
                while monotonic()-hub.last_view < 45:
                    server.handle_request()
            else:
                server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            hub.stop()


if __name__ == "__main__":
    main()
