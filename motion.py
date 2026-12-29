"""X30 TCP Type 2. Only explicit commands can start a movement.

Call route() ONLY from the local Wi-Fi route verifier. All timestamps use
time.monotonic() at the start of the measurement. The HTTP layer must check
loopback, Host, Origin and the page token even for stop/estop.
"""
import math
import secrets
from x30_settings import PC_IP as SOURCE
import socket
import struct
import threading
import time
import xml.etree.ElementTree as ET
from collections import deque

import x30


TARGET = ("192.168.1.106", 30000)
AXES = {"forward": 1, "back": 2, "turn_left": 3, "turn_right": 4, "left": 11, "right": 12}
CODES = dict(AXES, zero=6, estop=13, stop=14, lie=15, stand=16, step=18)
LABEL = dict(forward="前进", back="后退", turn_left="左转", turn_right="右转",
             left="左移", right="右移", zero="清零", estop="软急停", stop="停步",
             lie="趴下", stand="站立", step="踏步")
GOAL = {"stand": (2, 3), "step": (4,), "lie": (0,), "zero": (4,),
        "stop": (0, 2, 3), "estop": (6,)}
SAFETY = {"stop", "estop", "zero"}
MAX_AGE = {"state": .80, "task": 2.2, "obstacle": 2.2, "battery": 5., "motors": 5.}
SENSOR = dict(state="本体状态", task="导航任务", obstacle="障碍", battery="电池", motors="关节温度")
MOTORS = [leg + joint for leg in ("LeftFront", "LeftBack", "RightFront", "RightBack")
          for joint in ("Sway", "Hip", "Knee")]


def _number(data, key):
    v = data[key]
    if type(v) not in (str, int, float) or not math.isfinite(float(v)):
        raise ValueError(key)
    return float(v)


def _read_ack(conn, frame_id, action, deadline):
    def read(n):
        data = bytearray()
        while len(data) < n:
            if time.monotonic() >= deadline:
                raise TimeoutError("回执超时")
            try:
                part = conn.recv(n - len(data))
            except socket.timeout:
                continue
            if not part:
                raise EOFError("连接中断")
            data.extend(part)
        return bytes(data)

    magic, size, seq = x30.HEADER.unpack(read(x30.HEADER.size))
    if (magic, seq) != (x30.SYNC, frame_id) or not 0 < size <= 4096:
        raise ValueError("回执帧有误")
    tree = ET.fromstring(read(size))
    if (tree.tag != "PatrolDevice" or tree.findtext("Type") != "2"
            or tree.findtext("Command") != str(CODES[action])):
        raise ValueError("回执指令不匹配")
    if tree.findtext("Items/ErrorCode") != "0":
        raise ValueError("设备拒绝或缺失成功回执")
    if time.monotonic() >= deadline:
        raise TimeoutError("回执延迟过高")


class MotionHub:
    """One operator, one direction at a time. No retry of a lost request."""

    def __init__(self, extra_guard=None):
        self._extra_guard = extra_guard
        self._lock = threading.RLock()
        self._sent_event = threading.Condition(self._lock)
        self._done = threading.Event()
        self._watch = None
        self._idx = self._route_at = 0
        self._samples = {}
        self._lease = self._direction = self._pending = ""
        self._seq = self._expires = self._beat = self._pressed = self._next = 0
        self._last_move = 0
        self._pose = self._mode = self._sent = self._requested = 0
        self._ack = self._active = False
        self._speed = .10
        self._last = "只读监测，未使能"
        self._prefix = ""
        self._serial = self._frame = 0
        self._conn = None
        self._acks = deque()
        self._workers = set()

    def start(self):
        with self._lock:
            if self._watch is None:
                self._watch = threading.Thread(target=self._run, daemon=True, name="X30 deadman")
                self._watch.start()

    def stop(self):
        with self._lock:
            if self._lease:
                self._lock_out("服务退出")
            self._done.set()
            threads = list(self._workers)
        for thread in threads:
            thread.join(.6)

    def _run(self):
        while not self._done.wait(.01):
            with self._lock:
                now = time.monotonic()
                self._check(now)
                if self._direction and now >= self._next and self._pressed > self._last_move:
                    self._issue(self._direction)

    def route(self, ok, idx, stamp=None):
        with self._lock:
            now = time.monotonic()
            stamp = now if stamp is None else stamp
            valid = ok is True and type(idx) is int and 0 < idx < 2**32 and 0 <= now - stamp < 15.
            if not valid or idx != self._idx or not self._routed(now):
                self._idx = 0
                self._samples.clear()
                if self._lease or self._pending or self._conn:
                    self._clear()
                    self._last = "路由中断，已锁定，请用手柄确认停车"
                if self._conn:
                    self._conn.close()
                    self._conn = None
                    self._acks.clear()
                    self._sent_event.notify_all()
            if valid:
                self._idx, self._route_at = idx, stamp

    def update(self, kind, items, stamp=None):
        if kind not in MAX_AGE:
            return
        with self._lock:
            now = time.monotonic()
            stamp = now if stamp is None else stamp
            if (items and isinstance(items, dict) and self._routed(now)
                    and 0 <= now - stamp < .35):
                self._samples[kind] = (stamp, dict(items))
            else:
                self._samples.pop(kind, None)
            self._check(now)

    def _routed(self, now):
        return bool(self._idx) and 0 <= now - self._route_at < 15.

    def _state(self, key):
        return _number(self._samples["state"][1], key)

    def _reason(self, now):
        if self._done.is_set() or not self._watch or not self._watch.is_alive():
            return "控制监护未运行"
        if not self._routed(now):
            return "等待 机器人网卡 路由核验"
        for key, limit in MAX_AGE.items():
            if key not in self._samples or not 0 <= now - self._samples[key][0] < limit:
                return SENSOR[key] + "缺失或过期"
        try:
            pose, mode = self._state("MotionState"), self._state("ControlMode")
            if pose not in (0, 2, 3, 4) and not (self._sent and
                    (self._pending, pose) in (("stand", 1), ("lie", 5))):
                return "运动状态不允许操控"
            if mode not in (0, 1) or (self._lease and self._mode == 1 and mode == 0):
                return "控制模式异常或手柄接管"
            if self._lease:
                change = pose != self._pose and {pose, self._pose} != {2, 3}
                if change and not (self._sent and (pose in GOAL.get(self._pending, ())
                        or (self._pending, pose) in (("stand", 1), ("lie", 5)))):
                    return "检测到外部姿态切换"
                self._mode = mode
            if self._state("OnDockState") or self._state("ChargeState"):
                return "在桩、充电或充电状态异常"
            if self._state("GaitState") or self._state("MotorState"):
                return "非普通行走步态或电机告警"
            if self._state("Location") or self._state("MapUpdateState"):
                return "定位或地图状态异常"
            velocity = abs(self._state("Speed"))
            if velocity > .30 or (velocity > .03 and not (self._direction or self._pending == "zero")):
                return "检测到非预期速度"
            task = self._samples["task"][1]
            if _number(task, "Status") or _number(task, "ErrorCode"):
                return "导航中或任务异常"
            if _number(self._samples["obstacle"][1], "ObsState"):
                return "路径有障碍或障碍状态异常"
            battery = self._samples["battery"][1]
            if not 20 < self._state("Electricity") <= 100 or not 20 < _number(battery, "BatteryLevel") <= 100:
                return "电量须高于 20%"
            if _number(battery, "ProtectedState") or not 0 < _number(battery, "BatteryTemperature") < 50:
                return "电池保护或电池温度超出试调范围"
            if any(not 0 < _number(self._samples["motors"][1], k) < 65 for k in MOTORS):
                return "关节温度超出试调范围"
        except (KeyError, TypeError, ValueError, OverflowError):
            return "安全状态字段缺失或无效"
        return self._extra_guard() if self._extra_guard else ""

    def _clear(self):
        self._serial += 1  # invalidate any worker still waiting in connect()
        self._lease = self._direction = self._pending = ""
        self._active = self._ack = False
        self._sent = 0

    def _lock_out(self, reason):
        active = self._active
        moving = bool(self._direction)
        # Disarming cannot undo a posture change which has reached the wire.
        # Keep waiting for its feedback before another operator can re-arm.
        if self._lease and self._sent and self._pending in ("stand", "lie"):
            self._lease = ""
            self._prefix = reason + "，已锁定，"
            self._last = self._prefix + "请现场确认" + LABEL[self._pending] + "状态"
            return
        try:
            # Never send a TCP mode-switching command over a physical takeover.
            takeover = (self._state("MotionState") in (6, 7)
                        or (self._mode == 1 and self._state("ControlMode") == 0))
        except (KeyError, ValueError, TypeError, OverflowError):
            takeover = False
        self._clear()
        self._last = reason + "，已锁定"
        if active:
            if self._routed(time.monotonic()) and not takeover:
                self._issue("stop", prefix=self._last + "，", zero_first=moving)
            else:
                self._last += "，请用手柄确认停车"

    def _check(self, now):
        if self._lease:
            reason = self._reason(now)
            if now >= self._expires or now - self._beat >= .32:
                reason = "授权或页面心跳超时"
            if self._direction and now - self._pressed >= .29:
                reason = "按住信号超时"
            if reason:
                self._lock_out(reason)
                return
        if self._pending:
            action = self._pending
            if (self._ack and "state" in self._samples and self._samples["state"][0] > self._sent
                    and 0 <= now - self._samples["state"][0] < MAX_AGE["state"]):
                try:
                    pose = self._state("MotionState")
                    reached = pose in GOAL[action] and abs(self._state("Speed")) <= .03
                except (KeyError, ValueError, TypeError, OverflowError):
                    reached = False
                if reached:
                    self._last = self._prefix + LABEL[action] + "已回执，已读到目标状态"
                    if action == "zero":
                        self._last = "清零已回执，前向速度接近零，仍在踏步"
                    self._pose, self._pending, self._sent = pose, "", 0
                    return
            if now - self._requested > (2.0 if action == "zero" else 8.0):
                self._lock_out(LABEL[action] + "未确认，请现场核实")

    def _allowed(self, now, reason):
        if self._done.is_set():
            return []
        actions = []
        if self._routed(now) and self._pending != "estop":
            actions += ["estop"]
            if self._pending != "stop":
                actions += ["stop"]
        if self._lease:
            actions += ["disarm"]
        if self._pending or reason:
            return actions
        if not self._direction:
            actions.append("speed")
        if not self._lease:
            return actions + ["arm"]
        pose = self._state("MotionState")
        if pose == 0:
            return actions + ["stand"]
        if pose in (2, 3):
            return actions + ["step", "lie"]
        return actions + ["move", "zero"] if pose == 4 else actions

    def snapshot(self):
        with self._lock:
            now = time.monotonic()
            self._check(now)
            reason = self._reason(now)
            return dict(armed=bool(self._lease), ready=not reason and not self._pending,
                        reason=reason or ("等待" + LABEL[self._pending] + "状态回读" if self._pending else ""),
                        direction=self._direction, last=self._last, pending=self._pending,
                        speed=self._speed, allowed=self._allowed(now, reason),
                        expires_ms=max(0, int((self._expires - now) * 1000)) if self._lease else 0)

    def command(self, payload):
        if not isinstance(payload, dict) or type(payload.get("action")) is not str:
            return dict(ok=False, message="无效操作")
        with self._lock:
            now = time.monotonic()
            self._check(now)
            action = payload["action"]
            reason = self._reason(now)
            allowed = self._allowed(now, reason)
            if action not in ("arm", "stop", "estop") and not (action == "speed" and not self._lease):
                if not self._lease or self._lease != payload.get("lease"):
                    return dict(ok=False, message="请重新使能")
                seq = payload.get("seq")
                if type(seq) is not int or not self._seq < seq <= 2**53 - 1:
                    if action == "disarm" or (action == "zero" and self._direction):
                        self._lock_out("释放请求乱序")
                    return dict(ok=False, message="操作已过期")
                self._seq = seq
                if action == "heartbeat":
                    self._beat = now
                    return dict(ok=True, message="心跳")
            if action not in allowed:
                return dict(ok=False, message=reason or "当前状态不允许此操作")
            if action == "arm":
                if payload.get("confirmed") is not True:
                    return dict(ok=False, message="请先确认现场安全、手柄待命且无其他控制源")
                self._lease = secrets.token_hex(24)
                self._pose, self._mode = self._state("MotionState"), self._state("ControlMode")
                self._seq, self._beat, self._expires = 0, now, now + 120.
                self._last = "已使能，未发动作"
                return dict(ok=True, message=self._last, lease=self._lease)
            if action == "speed":
                v = payload.get("speed")
                if type(v) not in (float, int) or not .05 <= v <= .20 or round(v, 2) != v:
                    return dict(ok=False, message="速度须为 0.05–0.20，步进 0.01")
                self._speed = v
                return dict(ok=True, message="速度上限已设置")
            if action == "disarm":
                self._lock_out("已解除使能")
            elif action == "move":
                direction = payload.get("direction")
                if type(direction) is not str or direction not in AXES or self._direction not in ("", direction):
                    return dict(ok=False, message="方向无效或请先松开清零")
                self._beat = self._pressed = now
                if not self._direction:
                    self._direction = direction
                    self._issue(direction)
            else:
                zero_first = action == "stop" and bool(self._direction)
                if action in ("stop", "estop"):
                    self._clear()
                self._direction = ""
                self._issue(action, zero_first=zero_first)
            return dict(ok=True, message=self._last)

    def _issue(self, action, prefix="", zero_first=False):
        # Called under lock. A new intent supersedes an unsent instruction.
        self._serial += 1
        now = time.monotonic()
        if action in AXES:
            self._next = math.inf
        else:
            self._pending, self._requested, self._ack, self._sent = action, now, False, 0
        self._prefix = prefix
        self._last = prefix + LABEL[action] + "请求中"
        if self._conn:
            self._write(self._conn, action, now, zero_first)
        else:
            worker = threading.Thread(target=self._exchange, name="X30 " + action,
                                      args=(self._idx, self._serial, action, now, zero_first), daemon=True)
            self._workers.add(worker)
            worker.start()

    def _write(self, conn, action, now, zero_first=False):
        if zero_first:
            self._write(conn, "zero", now)
            if self._conn is not conn:
                return
        self._frame = (self._frame + 1) % 65536
        value = "-1"
        if action in AXES:
            speed = min(.08, self._speed) if action in ("left", "right") else self._speed
            value = f"{speed:.2f}"
            self._next = now + .25
            self._last_move = now
        if action in AXES or action == "step":
            self._active = True
        if action not in AXES:
            self._sent = now
        self._acks.append((self._frame, action, now + .20, self._serial))
        self._sent_event.notify_all()
        try:
            conn.sendall(x30.frame(2, CODES[action], f"<Items><Value>{value}</Value></Items>", self._frame))
        except OSError:
            self._failed("写入失败")

    def _failed(self, reason):
        if self._conn:
            self._conn.close()
            self._conn = None
        self._acks.clear()
        self._sent_event.notify_all()
        self._lock_out(reason + "，请用手柄确认")

    def _exchange(self, idx, serial, action, created, zero_first):
        # Keep one TCP stream during the hold. Release can write immediately,
        # ordered after the moving frame, without waiting for ACK or reconnect.
        conn = None
        try:
            conn = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            with conn:
                conn.setsockopt(socket.IPPROTO_IP, getattr(socket, "IP_UNICAST_IF", 31), struct.pack("!I", idx))
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                conn.bind((SOURCE, 0))
                conn.settimeout(.12)
                conn.connect(TARGET)
                conn.settimeout(.015)
                with self._lock:
                    now = time.monotonic()
                    if serial != self._serial:
                        return
                    if idx != self._idx or not self._routed(now) or now - created >= .15:
                        self._failed("路由失效或建连延迟过高")
                        return
                    if action not in SAFETY:
                        self._check(now)
                        if not self._lease or serial != self._serial:
                            return
                    self._conn = conn
                    self._write(conn, action, now, zero_first)
                while True:
                    with self._lock:
                        if self._conn is not conn:
                            return
                        if not self._acks:
                            if self._direction:
                                self._sent_event.wait(.05)
                                continue
                            self._conn = None
                            return
                        frame_id, name, deadline, sent_serial = self._acks[0]
                    _read_ack(conn, frame_id, name, deadline)
                    with self._lock:
                        if self._conn is not conn:
                            return
                        self._acks.popleft()
                        if sent_serial == self._serial:
                            self._last = self._prefix + LABEL[name] + "已收到成功回执"
                            if self._pending == name:
                                self._ack = True
        except (OSError, ValueError, ET.ParseError, EOFError, LookupError) as exc:
            with self._lock:
                if (conn is not None and self._conn is conn) or serial == self._serial:
                    self._failed(LABEL[action] + "通信失败 " + str(exc))
        finally:
            with self._lock:
                self._workers.discard(threading.current_thread())
