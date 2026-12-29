"""Explicit X30 manual remote terminal, separate from the navigation TCP API.

No transmission on startup, observation, mode selection, or arm. Firmware
posture requests are toggles. They never retry and never run as a sequence.
"""
import math
import secrets
from x30_settings import PC_IP as SOURCE
import socket
import struct
import threading
from time import monotonic, time

from telemetry import fresh, valid_temperatures, event_warning

HOST = ("192.168.1.103", 43893)
# Manual remote terminal, walking gait, normal height. See vendor control/state.
AXES = {"forward": (0x21010130, 1.50), "back": (0x21010130, -.75),
        "left": (0x21010131, -.15), "right": (0x21010131, .15),
        "turn_left": (0x21010135, -.45), "turn_right": (0x21010135, .45)}
BUTTON = {"stand":0x21010202, "lie":0x21010202, "force":0x2101020A,
          "step":0x21010201, "stop":0x21010201, "estop":0x21010C0E}
# Firmware can settle in either stationary stance after rising or stopping.
# Never infer an owned step from a stand request.
GOAL = {"stand":(2,3), "force":(3,), "step":(4,), "stop":(2,3), "lie":(0,), "estop":(6,)}
LABEL = {"stand":"站立","lie":"趴下","force":"力控站立","step":"踏步","stop":"停步","estop":"软急停"}
OPTIONS = {0:("stand",), 2:("force","lie"), 3:("step","lie"), 4:("move","zero")}
MAX_MS = {"state":140, "gait":160, "odom":150, "handle":150, "mode":2700,
          "battery_state":1900,"motor_temp":2300,"charge_manager":2200}


def axis_value(direction, speed):
    code, limit = AXES[direction]
    v = min(.08, speed) if direction in ("left","right") else speed
    return code, int(32767 * v / limit)


class UdpWriter:
    def __init__(self):
        self.sock = None

    def send(self, idx, code, value):
        if self.sock is None:
            self.sock = socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
            self.sock.settimeout(.02)
            option = getattr(socket, "IP_UNICAST_IF", 31)
            self.sock.setsockopt(socket.IPPROTO_IP, option, struct.pack("!I", idx))
            self.sock.bind((SOURCE, 0))
            self.sock.connect(HOST)
        if self.sock.send(struct.pack("<IiI", code, value, 0)) != 12:
            raise OSError("数据报未完整发送")

    def close(self):
        if self.sock:
            self.sock.close()
            self.sock = None


def guard(r, pose, active=False, *, tcp_posture=False):
    for k, ttl in MAX_MS.items():
        sample = r.get(k, {})
        age = sample.get("age_ms")
        if (not sample.get("online") or age is None or not 0 <= age < ttl
                or not sample.get("data")):
            return (sample.get("topic") or k)+" 数据缺失或延迟"
    try:
        if pose not in OPTIONS and pose not in (1,5):
            return "机身状态不允许手动控制"
        if fresh(r,"mode")["value"] not in ((0,1) if tcp_posture else (0,)):
            return "机身未处于手动模式"
        if fresh(r,"gait")["value"] != 0:
            return "仅支持普通行走步态"
        if fresh(r,"charge_manager")["value"] != 0:
            return "回充状态非空闲"
        batt = fresh(r,"battery_state")
        if not 20 < batt["level"] <= 100 or batt["protected_state"] != 0 or not batt["voltage"] > 0:
            return "电量不足、电池保护或读数异常"
        if not batt["temperatures"] or not all(0 < x < 50 for x in batt["temperatures"]):
            return "电池温度异常"
        temps = fresh(r,"motor_temp")["value"]
        if not valid_temperatures(temps) or not all(0 < x < 65 for x in temps):
            return "电机温度异常"
        warning = event_warning(r, manual=not tcp_posture)
        if warning:
            return warning
        stick = fresh(r,"handle")
        if any(len(stick[field]) != 3 or not all(map(math.isfinite,stick[field]))
               for field in ("linear","angular")):
            return "摇杆输入无效"
        if any(abs(x) > .001 for field in ("linear","angular") for x in stick[field]):
            return "检测到摇杆输入，已停止电脑输出"
        odom = fresh(r,"odom")
        vx, vy, wz = odom["linear"][0], odom["linear"][1], odom["angular"][2]
        if odom["child_frame"] != "base_link" or not all(map(math.isfinite,(vx,vy,wz))):
            return "缺少机体系速度"
        if math.hypot(vx,vy) > (.32 if active else .04) or abs(wz) > (.45 if active else .10):
            return "检测到非预期运动"
    except (IndexError, KeyError, TypeError, ValueError):
        return "实机反馈字段不完整"
    return ""


class ManualHub:
    def __init__(self, source, writer=None, *, posture_only=False, client_profile=False):
        self.posture_only = posture_only
        self.client_profile = bool(client_profile and posture_only)
        self.client_id = ""
        self.client_at = self.client_count = self.client_seq = 0
        self.transition = None
        self._source, self._writer = source, writer or UdpWriter()
        self._lock = threading.RLock()
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="X30 manual deadman")
        self.idx = self.route_at = self.seq = self.expires = self.beat = self.pressed = 0
        self.pose = self.observed = None
        self.stable = self.sent = self.next_tx = self.zero_until = 0
        self.lease = self.direction = self.pending = ""
        self.speed = .05
        self.owned_step = False
        self.last = "仅起卧 · 尚未发送" if posture_only else "直连手动 · 未使能"
        self.tx_count = 0

    def start(self):
        self._thread.start()

    def stop(self):
        with self._lock:
            if self.lease:
                try:
                    now = monotonic()
                    pose, err = self._read(now)
                    self._disarm(now,pose,err,"服务结束")
                except OSError:
                    pass
            self._done.set()
            self._lockout("服务结束")
        if self._thread.is_alive():
            self._thread.join(.3)

    def route(self, ok, idx):
        with self._lock:
            if not ok or idx != self.idx or monotonic()-self.route_at >= 15:
                self._disconnect()
                if self.lease or self.pending:
                    self._lockout("直连失效，请现场确认", preserve=True)
                self.observed = None
            self.idx, self.route_at = (idx if ok else 0), monotonic()

    def _lockout(self, message, preserve=False):
        self._disconnect()
        self.lease = self.direction = ""
        if not preserve:
            self.pending = ""
        self.zero_until = 0
        self.owned_step = False
        self._writer.close()
        self.last = message

    def _disconnect(self):
        if self.client_id:
            self.client_id = ""
            self.client_count = 0
            self._writer.close()

    def _client_request(self, obj, now):
        # One foreground page, one UDP socket. No independent keepalive timer.
        op = obj["action"]
        if op=="client_open":
            status=self._status(now)
            if self.client_id or self.pending or obj.get("confirmed") is not True or not status["ready"]:
                return dict(ok=False,message=status["reason"] or "已有控制页面")
            self.client_id=secrets.token_urlsafe(24)
            self.client_at=now
            self.client_seq=self.client_count=0
            return dict(ok=True,client=self.client_id,message="本地会话已建立，等待前台心跳")
        if not self.client_id or obj.get("client")!=self.client_id:
            return dict(ok=False,message="本页会话已结束")
        if op=="client_close":
            self._disconnect()
            return dict(ok=True,message="心跳已结束")
        seq=obj.get("seq")
        if type(seq) is not int or seq!=self.client_seq+1 or now-self.client_at>=.48:
            self._disconnect()
            return dict(ok=False,message="前台心跳失效")
        pose,err=self._read(now)
        if err or pose not in (0,1,2,3,5):
            self._disconnect()
            return dict(ok=False,message=err or "姿态已变化")
        if self.client_count and now-self.client_at<.10:
            return dict(ok=False,message="请求过快")
        self._writer.send(self.idx,0x21040001,0)
        # X30 interface specification v1.0.2, pp. 9–10. Confirm once on
        # the same socket after the periodic heartbeat has started.
        if self.client_count == 1:
            self._writer.send(self.idx,0x21020001,0)
        self.client_count+=1
        self.client_seq,self.client_at=seq,now
        return dict(ok=True,message="终端心跳已发送")

    def _read(self, now):
        if not self.idx or now-self.route_at >= 15 or self._done.is_set() or not self._thread.is_alive():
            return None, "等待直连路径和监护线程"
        r = self._source()
        pose = fresh(r,"state").get("value")
        if pose != self.observed:
            self.observed, self.stable = pose, now
        err = guard(r, pose, bool(self.direction or self.zero_until or self.pending))
        if not err and not self.lease and not self.pending and pose not in (0,2,3):
            err = "请先用手柄确认趴下或稳定站立"
        return pose, err

    def _send(self,code,value=0):
        if self.posture_only and (code not in (BUTTON["stand"],BUTTON["estop"]) or value != 0):
            raise ValueError("起卧模式不支持此指令")
        self._writer.send(self.idx,code,value)
        self.tx_count += 1  # Local UDP sends only. Not a robot acknowledgement.

    def _neutral(self):
        for code in (0x21010130,0x21010131,0x21010135):
            self._send(code,0)

    def _button(self, name, now):
        self._send(BUTTON[name])
        self.pending, self.sent = name, now
        self.last = LABEL[name]+"已发送，等待机身反馈"
        if name in ("stop","estop"):
            self.lease = self.direction = ""
            self.zero_until = 0
            self.owned_step = False

    def _release(self,now):
        self.direction = ""
        self._neutral()
        self.zero_until, self.next_tx = now+.12, now+.02
        self.last = "已请求速度清零，仍在踏步"

    def _disarm(self, now, pose, error, message):
        # Never blindly toggle START/STOP on loss of feedback, on physical
        # takeover, or when a previous transition is still uncertain.
        if self.owned_step and not error and not self.pending and pose == 4 and now-self.stable >= .35:
            self._neutral()
            self._button("stop",now)
        else:
            self._lockout(message+"，请现场确认机身状态", preserve=True)

    def _check(self, now, transmit=False):
        pose, err = self._read(now)
        if self.pending:
            action = self.pending
            trace = self.transition if self.posture_only and action in ("stand","lie") else None
            if trace and trace["states"][-1]["value"]!=pose and len(trace["states"])<32:
                trace["states"].append(dict(value=pose,ms=round((now-self.sent)*1000)))
            if trace and err:
                trace["warning"]=err
            if (pose in GOAL[action] and now-self.sent >= .22 and now-self.stable >= .20
                    and (not err or action == "estop")):
                self.pending, self.pose = "", pose
                self.owned_step = action=="step"
                self.last = "已读到"+LABEL[action]+"目标状态"
                if trace:
                    trace.update(result="confirmed",elapsed_ms=round((now-self.sent)*1000))
                if not self.lease and not self.client_id:
                    self._writer.close()
            elif now-self.sent >= 8:
                if trace:
                    trace.update(result="timeout",elapsed_ms=round((now-self.sent)*1000))
                self._lockout("动作未确认，不重发，请现场核实")
            elif self.lease and pose not in (self.pose, *GOAL[action], {"stand":1,"lie":5}.get(action,-1)):
                err = "检测到其他状态变化"
        if self.lease:
            if err or (not self.pending and pose != self.pose):
                self._lockout((err or "检测到外部状态切换")+"，请用手柄确认", preserve=True)
            elif now >= self.expires or now-self.beat >= .32 or (self.direction and now-self.pressed >= .27):
                self._disarm(now,pose,err,"操作授权或心跳过期")
            elif transmit and now >= self.next_tx:
                if self.direction:
                    self._send(*axis_value(self.direction,self.speed))
                    self.next_tx = now + .020
                elif self.zero_until:
                    if now < self.zero_until:
                        self._neutral()
                        self.next_tx = now + .020
                    else:
                        self.zero_until = 0
        return pose, err

    def _loop(self):
        while not self._done.wait(.004):
            with self._lock:
                if self.client_id and monotonic()-self.client_at>=.48:
                    self._disconnect()
                if not self.lease and not self.pending:
                    continue
                try:
                    self._check(monotonic(), True)
                except Exception:
                    self._lockout("直连输出异常，请用手柄确认", preserve=True)

    def _can_estop(self, now):
        return self.idx and now-self.route_at < 15 and not self._done.is_set() and self.pending!="estop"

    def _status(self,now):
        pose, reason = self._read(now)
        allowed = []
        if self._can_estop(now):
            allowed.append("estop")
        if self.lease:
            allowed.append("disarm")
        if self.pending:
            reason = "等待"+LABEL[self.pending]+"状态反馈"
        elif not reason and now-self.stable < .35:
            reason = "等待机身状态稳定"
        if not reason:
            if not self.direction and not self.zero_until:
                allowed.append("speed")
            if not self.lease:
                allowed.append("arm")
            elif pose == self.pose:
                if pose == 4 and self.owned_step:
                    allowed.append("stop")
                    if not self.zero_until:
                        allowed.extend(OPTIONS[4])
                elif pose != 4:
                    allowed.extend(OPTIONS.get(pose,()))
        if self.posture_only:
            allowed = [a for a in allowed if a=="estop"]
            if not reason and not self.pending and pose in (0,2,3) and (
                    not self.client_profile or (self.client_count>=5 and now-self.client_at<.48)):
                allowed.append("stand" if pose==0 else "lie")
        return dict(armed=bool(self.lease), ready=not reason, allowed=allowed, reason=reason,
                    posture_only=self.posture_only, pose=pose,
                    client_profile=self.client_profile, client_active=bool(self.client_id),
                    client_count=self.client_count,
                    transition=({**self.transition,"states":list(self.transition["states"])} if self.transition else None),
                    speed=self.speed, direction=self.direction, pending=self.pending, last=self.last,
                    tx_count=self.tx_count,
                    expires_ms=max(0,int((self.expires-now)*1000)) if self.lease else 0)

    def snapshot(self):
        with self._lock:
            return self._status(monotonic())

    def command(self, obj):
        with self._lock:
            try:
                return self._command(obj)
            except OSError:
                self._lockout("直连写入失败，请用手柄确认")
                return dict(ok=False,message=self.last)

    def _command(self, obj):
        action = obj.get("action")
        if action in ("stop","estop") and obj.get("confirmed") is not True:
            return dict(ok=False,message="请先确认")
        now = monotonic()
        # A confirmed emergency request must not wait for a telemetry read
        # or precede itself with a watchdog-triggered stop toggle.
        if action == "estop":
            if not self._can_estop(now):
                return dict(ok=False,message="直连不可用或软急停已请求")
            if self.transition and self.pending in ("stand","lie"):
                self.transition["result"]="interrupted"
            self._disconnect()
            self._button("estop",now)
            return dict(ok=True,message=self.last)
        if self.posture_only:
            if self.client_profile:
                if action in ("client_open","client_tick","client_close"):
                    return self._client_request(obj,now)
                if not self.client_id or obj.get("client")!=self.client_id:
                    return dict(ok=False,message="请先建立本页控制会话")
            status=self._status(now)
            if (action not in ("stand","lie") or obj.get("confirmed") is not True or
                    type(obj.get("expected_pose")) is not int or obj["expected_pose"] != status["pose"] or
                    type(obj.get("expected_tx")) is not int or obj["expected_tx"]!=self.tx_count or
                    action not in status["allowed"]):
                return dict(ok=False,message=status["reason"] or "姿态或请求已变化，请查看实机反馈")
            self._button(action,now)
            self.transition=dict(number=self.tx_count,action=action,pc_ms=round(time()*1000),
                                 states=[dict(value=status["pose"],ms=0)],result="waiting",warning="")
            return dict(ok=True,message=self.last)
        pose, err = self._check(now)
        status = self._status(now)
        if action not in ("arm","speed") or self.lease:
            seq = obj.get("seq")
            if not self.lease or obj.get("lease") != self.lease:
                return dict(ok=False,message="本页未获直连授权")
            if type(seq) is not int or not self.seq < seq < 2**53:
                if action in ("zero","disarm","stop"):
                    self._disarm(now,pose,err,"释放请求乱序")
                return dict(ok=False,message="操作已过期", superseded=True)
            self.seq = seq
            if action == "heartbeat":
                self.beat = now
                return dict(ok=True,message="心跳")
        if action not in status["allowed"]:
            return dict(ok=False,message=status["reason"] or "机身状态不允许此操作")
        if action == "arm":
            if obj.get("confirmed") is not True or obj.get("manualConfirmed") is not True:
                return dict(ok=False,message="请确认现场和手动直连条件")
            self.lease = secrets.token_hex(24)
            self.pose, self.seq, self.beat, self.expires = pose, 0, now, now+120
            self.last = "手动直连已启用，尚未发送动作"
            return dict(ok=True, lease=self.lease, message=self.last)
        if action == "disarm":
            self._disarm(now, pose, err, "直连授权已解除")
        elif action == "speed":
            v = obj.get("speed")
            if type(v) not in (float,int) or not .05 <= v <= .20 or round(v,2)!=v:
                return dict(ok=False,message="速度设置无效")
            self.speed = v
            return dict(ok=True,message="已调整速度上限")
        elif action == "move":
            direction = obj.get("direction")
            if type(direction) is not str or direction not in AXES or self.direction not in ("",direction):
                return dict(ok=False,message="请先松开方向键")
            self.direction, self.pressed, self.beat = direction, now, now
            self.last = "正在请求运动，请观察实机"
        elif action == "zero":
            self._release(now)
        elif action == "stop":
            self._neutral()
            self._button(action,now)
        else:
            self._button(action,now)
        return dict(ok=True,message=self.last)
