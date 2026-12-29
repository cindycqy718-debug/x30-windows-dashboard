"""X30 TCP Type 2. Only explicit commands can start a movement.

Call route() ONLY from the local Wi-Fi route verifier. All timestamps use
time.monotonic() at the start of the measurement. The HTTP layer must check
loopback, Host, Origin and the page token even for stop/estop.
"""
import math
import secrets
import socket
import struct
import threading
import time
import xml.etree.ElementTree as ET
from collections import deque

import x30
from manual import guard
from telemetry import fresh
from x30_settings import PC_IP as SOURCE


TARGET = ("192.168.1.106", 30000)
AXES = {"forward": 1, "back": 2, "turn_left": 3, "turn_right": 4, "left": 11, "right": 12}
CODES = dict(AXES, zero=6, estop=13, stop=14, lie=15, stand=16, step=18)
LABEL = dict(forward="前进", back="后退", turn_left="左转", turn_right="右转",
             left="左移", right="右移", zero="清零", estop="软急停", stop="停步",
             lie="趴下", stand="起立", step="开始运动")
GOAL = {"stand": (2, 3), "step": (4,), "lie": (0,), "zero": (4,),
        "stop": (0, 2, 3), "estop": (6,)}
SAFETY = {"stop", "estop", "zero"}
TRANSIT = {"stand": (1, 2), "lie": (2, 3, 4, 5), "step": (3,)}
ACK_LIMIT = {"stand": 11., "lie": 10., "step": 5., "stop": 5., "zero": .65, "estop": 2.}
OBSERVE = {"stand": 14., "lie": 14., "step": 7., "stop": 7., "zero": 2., "estop": 4.}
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

    def __init__(self, feedback=None):
        self._feedback = feedback
        self._lock = threading.RLock()
        self._sent_event = threading.Condition(self._lock)
        self._done = threading.Event()
        self._watch = None
        self._idx = self._route_at = 0
        self._samples = {}
        self._lease = self._direction = self._pending = ""
        self._seq = self._expires = self._beat = self._pressed = self._next = 0
        self._last_move = 0
        self._release_seq = 0
        self._pose = self._mode = self._sent = self._requested = 0
        self._ack = self._active = False
        self._continuous = False
        self._speed_check = None
        self._speed = .05
        self._stable_from = self._tx_count = 0
        self._stable_pose = None
        self._takeover = False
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
                if self._direction and not self._acks and now >= self._next and self._pressed > self._last_move:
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
                    self._last = "路由中断，无法确认停步，请现场核实并按需使用机身急停"
                self._detach()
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

    def _detach(self):
        if self._conn:
            self._conn.close()
            self._conn = None
        self._acks.clear()
        self._sent_event.notify_all()

    def _check_body(self, pose, *, settling=False):
        # Separate receiver on .105. Never infer lateral/yaw standstill from
        # the TCP field Speed, which only reports the longitudinal component.
        if not self._feedback:
            return ""
        r = self._feedback()
        actual = fresh(r, "state").get("value")
        stick = fresh(r, "handle")
        if actual in (6, 7) or any(abs(x) > .001 for k in ("linear", "angular")
                                   for x in stick.get(k, ())):
            self._takeover = True
            return "检测到急停、摔倒或其他摇杆输入"
        changing = self._sent and self._pending in TRANSIT and not settling
        if actual != pose and not (changing and actual in
                (self._pose, *TRANSIT[self._pending], *GOAL[self._pending])):
            return "等待 .105 和 .106 姿态一致"
        active = not settling and bool(self._direction or self._pending)
        # In-place stepping on this X30 produces alternating yaw rates of about
        # +/-0.15 rad/s. Only our own acknowledged state-4 transition may use
        # the step estimator. Keep checking raw data, handle and motion bounds.
        stepping = (actual == pose == 4 and self._active and
                    self._pending in ("step", "zero", "") and "step_velocity" in r.get("odom", {}))
        issue = guard(r, actual, active or stepping, tcp_posture=True)
        if not issue and not active:
            od = fresh(r, "odom")
            vx, vy, wz = *od["linear"][:2], od["angular"][2]
            if stepping:
                if math.hypot(vx, vy) > .12 or abs(wz) > .28:
                    return "踏步时瞬时运动过大"
                net = r["odom"]["step_velocity"]
                if not net or len(net) != 3 or not all(map(math.isfinite, net)):
                    return "正在确认踏步稳定性"
                # Do not confirm a release from samples dominated by the
                # preceding command or by an earlier stationary interval.
                if self._pending == "zero" and time.monotonic()-self._sent < .40:
                    return "等待清零后的速度反馈"
                vx, vy, wz = net
            if math.hypot(vx, vy) > .03 or abs(wz) > .03:
                return "等待平移和转向速度接近零"
        # At rest between keys, a single 5 Hz navigation speed sample
        # can catch a footfall. Only the live, independent .105 step
        # estimate can qualify that sample for a short recheck.
        if not issue and self._speed_check is not None and not stepping:
            return "缺少踏步速度复核数据"
        return issue

    def _reason(self, now):
        self._takeover = False
        if self._done.is_set() or not self._watch or not self._watch.is_alive():
            return "控制监护未运行"
        if not self._routed(now):
            return "等待机器人网卡路由核验"
        for key, limit in MAX_AGE.items():
            if key not in self._samples or not 0 <= now - self._samples[key][0] < limit:
                return SENSOR[key] + "缺失或过期"
        try:
            pose, mode = self._state("MotionState"), self._state("ControlMode")
            changing = self._sent and pose in TRANSIT.get(self._pending, ())
            if pose not in (0, 2, 3, 4) and not changing:
                return "运动状态不允许操控"
            if pose == 4 and not self._active and not self._pending:
                return "检测到已有踏步，请先停步并核对机身"
            if mode not in (0, 1) or (self._lease and self._mode == 1 and mode == 0):
                return "控制模式异常或手柄接管"
            if self._lease:
                change = pose != self._pose and {pose, self._pose} != {2, 3}
                if change and not (changing or (self._sent and pose in GOAL.get(self._pending, ()))):
                    return "检测到外部姿态切换"
                self._mode = mode
            if self._state("OnDockState") or self._state("ChargeState"):
                return "在桩、充电或充电状态异常"
            if self._state("GaitState") or self._state("MotorState"):
                return "非普通行走步态或电机告警"
            # These are operator-directed Type 2 commands, never a map task.
            if self._state("Location") not in (0, 1) or self._state("MapUpdateState"):
                return "定位字段异常或正在更新地图"
            velocity = abs(self._state("Speed"))
            idle = not (self._direction or self._pending)
            if velocity > .30:
                return "检测到非预期速度"
            if idle and velocity > .04:
                if not (self._continuous and self._lease and self._active and self._pose == pose == 4
                        and self._feedback and velocity <= .08):
                    return "检测到非预期速度"
                stamp = self._samples["state"][0]
                if self._speed_check is None:
                    self._speed_check = stamp
                # A second high sample, or no prompt refresh, is a stop.
                if self._speed_check != stamp or now - stamp >= .30:
                    return "踏步前向速度持续异常"
            else:
                self._speed_check = None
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
            return self._check_body(pose)
        except (KeyError, TypeError, ValueError, OverflowError):
            return "安全状态字段缺失或无效"

    def _clear(self):
        self._serial += 1  # invalidate any worker still waiting in connect()
        self._lease = self._direction = self._pending = ""
        self._active = self._ack = False
        self._continuous = False
        self._speed_check = None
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
            takeover = (self._takeover or self._state("MotionState") in (6, 7)
                        or (self._mode == 1 and self._state("ControlMode") == 0))
        except (KeyError, ValueError, TypeError, OverflowError):
            takeover = False
        if self._pending or takeover:
            self._detach()
        self._clear()
        self._last = reason + "，已锁定"
        if active:
            if self._routed(time.monotonic()) and not takeover:
                self._issue("stop", prefix=self._last + "，", zero_first=moving)
            else:
                self._last += "，请现场确认停车"

    def _check(self, now):
        if self._lease:
            reason = self._reason(now)
            if self._expires is not None and now >= self._expires:
                reason = "长时间没有方向操作"
            if now - self._beat >= .32:
                reason = "页面心跳超时"
            if self._direction and now - self._pressed >= .29:
                reason = "按住信号超时"
            if reason:
                self._lock_out(reason)
                return
        if self._pending:
            action = self._pending
            if (self._sent and "state" in self._samples and self._samples["state"][0] > self._sent
                    and 0 <= now - self._samples["state"][0] < MAX_AGE["state"]):
                try:
                    pose = self._state("MotionState")
                    reached = pose in GOAL[action] and (action == "estop" or (
                        abs(self._state("Speed")) <= .03 and not self._check_body(pose, settling=True)))
                except (KeyError, ValueError, TypeError, OverflowError):
                    reached = False
                if not reached:
                    self._stable_from = 0
                elif not self._stable_from or pose != self._stable_pose:
                    self._stable_from, self._stable_pose = now, pose
                dwell = 3.3 if action == "stand" else .25
                stable = reached and (not self._feedback or now-self._stable_from >= dwell)
                if stable and (self._ack or (self._feedback and action in ("stand","lie","stop","estop"))):
                    self._last = self._prefix + LABEL[action] + ("已回执" if self._ack else "未获回执") + "，已读到目标状态"
                    if action == "zero":
                        self._last = "已收到清零回执，速度接近零 · 仍在踏步"
                    if action == "estop":
                        self._last = "机身报告急停状态，请现场核实"
                    if not self._ack:
                        self._serial += 1
                        self._detach()
                    self._pose, self._pending, self._sent = pose, "", 0
                    return
            else:
                self._stable_from = 0
            if now - self._requested > OBSERVE[action]:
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
        if self._pending or reason or self._speed_check is not None:
            return actions
        if not self._direction:
            actions.append("speed")
        if not self._lease:
            if self._state("MotionState") == 3:
                actions.append("begin")
            return actions + ["arm"]
        pose = self._state("MotionState")
        if pose == 0:
            return actions + ["stand"]
        if pose == 2:
            return actions + ["lie"]
        if pose == 3:
            return actions + ["step", "lie"]
        return actions + ["move", "zero"] if pose == 4 and self._active else actions

    def snapshot(self):
        with self._lock:
            now = time.monotonic()
            self._check(now)
            reason = self._reason(now)
            pose = None
            if "state" in self._samples and 0 <= now-self._samples["state"][0] < MAX_AGE["state"]:
                try:
                    pose = self._state("MotionState")
                except (KeyError, TypeError, ValueError, OverflowError):
                    pass
            if self._speed_check is not None and not reason:
                reason = "正在复核踏步速度"
            return dict(armed=bool(self._lease), ready=not reason and not self._pending,
                        pose=pose, tx_count=self._tx_count,
                        reason=reason or ("等待" + LABEL[self._pending] + "状态回读" if self._pending else ""),
                        direction=self._direction, last=self._last, pending=self._pending,
                        release_seq=self._release_seq, continuous_step=self._continuous,
                        speed=self._speed, allowed=self._allowed(now, reason),
                        expires_ms=None if self._lease and self._expires is None else
                        max(0, int((self._expires - now) * 1000)) if self._lease else 0)

    def command(self, payload):
        if not isinstance(payload, dict) or type(payload.get("action")) is not str:
            return dict(ok=False, message="无效操作")
        with self._lock:
            now = time.monotonic()
            action = payload["action"]
            if action in ("estop", "stop"):
                # Emergency always preempts a slow status query, a worker still
                # connecting, or a queued posture ACK. No stale ACK can re-arm.
                if self._done.is_set() or not self._routed(now) or self._pending in ("estop", action):
                    return dict(ok=False, message="未发送，请检查直连或正在等待的停止请求")
                zero_first = action == "stop" and bool(self._direction)
                if action == "estop" or self._pending:
                    self._detach()
                self._clear()
                self._issue(action, zero_first=zero_first)
                return dict(ok=True, message=self._last)
            self._check(now)
            reason = self._reason(now)
            allowed = self._allowed(now, reason)
            if action not in ("arm","begin") and not (action == "speed" and not self._lease):
                if not self._lease or self._lease != payload.get("lease"):
                    return dict(ok=False, message="请重新使能")
                seq = payload.get("seq")
                if type(seq) is not int or not self._seq < seq <= 2**53 - 1:
                    if action == "disarm" or (action == "zero" and self._direction):
                        self._lock_out("释放请求乱序")
                    return dict(ok=False, superseded=True, message="操作已过期")
                self._seq = seq
                if action == "heartbeat":
                    self._beat = now
                    return dict(ok=True, message="心跳")
            if action not in allowed:
                return dict(ok=False, message=reason or "当前状态不允许此操作")
            if action in ("arm","begin"):
                if payload.get("confirmed") is not True:
                    return dict(ok=False, message="请先确认现场安全、机身急停可用且无其他控制源")
                self._lease = secrets.token_hex(24)
                self._release_seq = 0
                self._pose, self._mode = self._state("MotionState"), self._state("ControlMode")
                self._continuous = action == "begin"
                self._seq, self._beat = 0, now
                # Awaiting direction in an owned step is a normal state.
                # Only movement has a key-input deadline in this mode.
                self._expires = None if self._continuous else now + 120.
                self._last = "已使能，未发动作"
                if action == "begin":
                    # Only an explicit operator request from force stance.
                    # Acquiring a lease by itself never issues an action.
                    self._issue("step")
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
                # Renew on a new press or a fresh OS key event only.
                # Network repeats and passive heartbeats cannot keep a lost key alive.
                if not self._direction or payload.get("keyInput") is True:
                    self._expires = now + 120.
                if not self._direction:
                    self._direction = direction
                    self._issue(direction)
            else:
                if action == "zero":
                    self._release_seq = self._seq
                    if self._continuous:
                        self._expires = None
                self._direction = ""
                self._issue(action)
            return dict(ok=True, message=self._last)

    def _issue(self, action, prefix="", zero_first=False):
        # Called under lock. A new intent supersedes an unsent instruction.
        self._serial += 1
        now = time.monotonic()
        if action in AXES:
            self._next = math.inf
        else:
            self._pending, self._requested, self._ack, self._sent = action, now, False, 0
            self._stable_from = 0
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
        self._acks.append((self._frame, action, now + ACK_LIMIT.get(action,.20), self._serial))
        self._sent_event.notify_all()
        try:
            conn.sendall(x30.frame(2, CODES[action], f"<Items><Value>{value}</Value></Items>", self._frame))
            self._tx_count += 1
        except OSError:
            self._failed("写入失败")

    def _failed(self, reason):
        self._detach()
        self._lock_out(reason + "，请现场核实")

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
