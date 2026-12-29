"""X30 4.3.1 single-shot TCP posture commands, operator initiated only."""
import copy
import json
import secrets
import socket
import struct
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import x30
from x30_settings import PC_IP
from manual import guard
from telemetry import fresh, nav_errors, number

NAMES = {"stand":"起立", "lie":"趴下", "estop":"软急停"}
CODES = {"stand":16, "lie":15, "estop":13}
FINAL = {"stand":(2,3), "lie":(0,), "estop":(6,)}
LOG = Path(__file__).with_name("X30-起卧实测.jsonl")


def state_check(state, pose):
    if number(state.get("ChargeState")) != 0 or number(state.get("OnDockState")) != 0:
        return "充电中、在桩或未取得充电状态"
    if number(state.get("MotionState")) != pose or pose not in (0,2,3):
        return "等待两路姿态一致且静止"
    if number(state.get("ControlMode")) not in (0,1):
        return "控制模式无法确认"
    if any(number(state.get(k)) != 0 for k in ("MotorState","GaitState","MapUpdateState")):
        return "电机、步态或地图任务状态异常"
    if not 20 < (number(state.get("Electricity")) or 0) <= 100:
        return "电量不足或状态无效"
    speed = number(state.get("Speed"))
    if speed is None or abs(speed) > .04:
        return "等待机身静止"
    return ""


def read_ack(sock, seq, action):
    magic, size, ident = x30.HEADER.unpack(x30.exact(sock,16))
    if magic != x30.SYNC or not 0 < size <= 4096 or ident != seq:
        raise ValueError("回执帧或序号不匹配")
    root = ET.fromstring(x30.exact(sock,size))
    typ, cmd, code = (root.findtext(k) for k in ("Type","Command","Items/ErrorCode"))
    matched = root.tag=="PatrolDevice" and typ=="2" and cmd==str(CODES[action])
    if not matched:
        return "unmatched", f"回执不匹配 Type={typ} Command={cmd} ErrorCode={code}"[:115]
    if code == "0":
        return "accepted", "主机已接受"
    if code is None:
        return "unknown", "回执未含 ErrorCode"
    return "rejected", "主机拒绝，错误码 "+code[:30]


class Posture:
    """Shares the console lock and existing subscriptions. No background sends."""
    def __init__(self, console):
        self.c = console
        self.count = self.serial = 0
        self.last = "仅起卧 · 尚未发送"
        self.pending = ""
        self.trace = None
        self.stable = self.start = self.route_at = 0
        self.prev = self.idx = None
        self.seq = secrets.randbelow(65000)

    def route(self, idx):
        if idx != self.idx:
            self.prev = None
            if self.pending:
                self._finish("interrupted", "连接已变化，请核对机身")
        self.idx = idx
        self.route_at = time.monotonic()

    def _nav(self, kind, limit, now):
        row = self.c.nav.get(kind)
        if row and 0 <= now-row[0] < limit:
            return row[2].get("items", {})
        return {}

    def _check(self, now):
        r = self.c.sensors.snapshot()
        pose = fresh(r, "state").get("value")
        if pose != self.prev:
            self.prev, self.stable = pose, now
        if not self.idx or self.c.exit.is_set() or not 0 <= now-self.route_at < 15:
            return pose, "等待机器人网卡直连"
        state = self._nav("state", .8, now)
        if not state:
            return pose, "等待导航主机实时状态"
        reason = state_check(state, pose)
        if reason:
            return pose, reason
        task = self._nav("task", 2.2, now)
        if any(number(task.get(k))!=0 for k in ("Status","ErrorCode")):
            return pose, "等待确认没有导航任务"
        nav = {k:{"items":self._nav(k,5,now)} for k in ("battery","motors")}
        nav["state"]={"items":state}
        if nav_errors(nav):
            return pose, "等待电池及电机数据"
        if number(nav["battery"]["items"].get("ProtectedState")) != 0:
            return pose, "电池保护状态异常"
        reason = guard(r, pose, tcp_posture=True)
        if not reason and now-self.stable < .4:
            reason = "等待姿态稳定"
        return pose, reason

    def snapshot(self):
        now = time.monotonic()
        pose, reason = self._check(now)
        allowed = ["estop"] if self.idx and now-self.route_at < 15 and self.pending!="estop" else []
        if self.pending:
            reason = "等待"+NAMES[self.pending]+"反馈"
            if self.pending=="lie" and pose==4:
                reason = "机身上报踏步，请保持距离，核对现场。仍在只读跟踪。"
        elif not reason:
            allowed.append("stand" if pose==0 else "lie")
        return dict(posture_only=True, tcp_posture=True, client_profile=False, channel="tcp",
                    ready=not reason, armed=False, direction="", speed=0, expires_ms=0,
                    tx_count=self.count, last=self.last, pending=self.pending, reason=reason,
                    allowed=allowed, pose=pose, transition=copy.deepcopy(self.trace))

    def _log(self):
        try:
            with LOG.open("a", encoding="utf-8") as out:
                out.write(json.dumps(self.trace,ensure_ascii=False,allow_nan=False)+"\n")
        except OSError:
            self.last += " · 本地记录写入失败"

    def _finish(self, result, message, *, log=True):
        self.last = message
        self.pending = ""
        self.serial += 1
        if self.trace is not None and self.trace["result"]=="waiting":
            if self.trace["ack"]=="waiting":
                self.trace.update(ack="unknown",reply="未取得独立回执")
            self.trace.update(result=result,elapsed_ms=round((time.monotonic()-self.start)*1000))
            if log:
                self._log()

    def interrupt(self):
        # Invalidate an in-flight connect immediately. A sent command cannot
        # be recalled. Do not wait for its response before an emergency stop.
        with self.c.lock:
            if self.pending:
                record = self.trace is not None and self.trace["result"] == "waiting"
                self._finish("interrupted", "已中断起卧跟踪，请核实机身状态", log=False)
                return self._log if record else None

    def command(self, obj, gate=None):
        # Reserve a single intent, then do the TCP connect outside the console lock.
        action = obj.get("action")
        with self.c.lock:
            if gate is not None and not gate(obj):
                return dict(ok=False,message="控制状态已变化，请重新核对机身")
            status = self.snapshot()
            if obj.get("confirmed") is not True or action not in status["allowed"]:
                return dict(ok=False,message=status["reason"] or "动作与实机姿态不符")
            if action != "estop":
                if any(type(obj.get(k)) is not int or obj[k]!=expected for k, expected in (
                        ("expected_pose",status["pose"]),("expected_tx",self.count),
                        ("expected_session",self.c.generation))):
                    return dict(ok=False,message="确认已失效，请重新核对机身")
            elif self.pending:
                self._finish("interrupted","已请求软急停")
            self.serial += 1
            ticket, idx, before, started = self.serial, self.idx, status["pose"], time.monotonic()
            self.pending = action
            self.seq = (self.seq+1)&65535
            seq = self.seq
        s = None
        try:
            s = socket.socket(socket.AF_INET,socket.SOCK_STREAM)
            s.settimeout(.38)
            s.setsockopt(socket.IPPROTO_IP,getattr(socket,"IP_UNICAST_IF",31),struct.pack("!I",idx))
            s.bind((PC_IP,0))
            s.connect((x30.NAV,30000))
            with self.c.lock:
                if ticket!=self.serial:
                    return dict(ok=False,message="请求已取消")
                now = time.monotonic()
                pose, reason = self._check(now)
                if now-started>.45 or self.c.exit.is_set() or idx!=self.idx:
                    raise ValueError("连接超时或已变化")
                if action!="estop" and (reason or pose!=before):
                    raise ValueError(reason or "机身状态变化")
                packet=x30.frame(2,CODES[action],"<Items><Value>-1</Value></Items>",seq)
                s.settimeout(.10)
                self.start = now
                self.count += 1
                self.trace = dict(number=self.count, action=action, code=CODES[action], frame=seq,
                    epoch=obj.get("epoch") if gate is not None else None,
                    source=s.getsockname(), destination="192.168.1.106:30000",
                    pc_ms=round(time.time()*1000), result="waiting", warning="",
                    ack="waiting", reply="等待主机回复", sent=False, states=[dict(value=before,ms=0)])
                s.sendall(packet)
                self.trace["sent"]=True
                self.last=NAMES[action]+"请求已发出，等待主机和机身反馈"
                self._log()
                threading.Thread(target=self._observe,args=(s,ticket,seq,action),daemon=True).start()
                s=None
                return dict(ok=True,message=self.last)
        except (ValueError,OSError,RuntimeError) as exc:
            with self.c.lock:
                if ticket==self.serial:
                    self._finish("interrupted","通信异常，请核对机身，未重试 · "+str(exc)[:90])
                return dict(ok=False,message=self.last)
        finally:
            if s is not None:
                s.close()

    def _observe(self,s,ticket,seq,action):
        def reply():
            with s:
                try:
                    # The first two rises took about 8.6 s through force-mode
                    # stabilization. Never retry on a late or missing reply.
                    s.settimeout(10)
                    ack, note=read_ack(s,seq,action)
                except socket.timeout:
                    ack,note="unknown","未取得独立回执"
                except (OSError,EOFError,ValueError,ET.ParseError,LookupError) as exc:
                    ack,note="unknown","未确认回执 · "+str(exc)[:64]
                with self.c.lock:
                    if ticket==self.serial:
                        self.trace.update(ack=ack,reply=note)
        threading.Thread(target=reply,daemon=True).start()
        settled=None
        while True:
            with self.c.lock:
                if ticket!=self.serial:
                    return
                self.observe(time.monotonic(),settled)
                if ticket!=self.serial:
                    return
                settled=self._settled
            time.sleep(.025)

    def observe(self,now,settled):
        t=self.trace
        action=self.pending
        elapsed=now-self.start
        ros=self.c.sensors.snapshot()
        pose=fresh(ros,"state").get("value")
        nav=self._nav("state",.8,now)
        second=number(nav.get("MotionState"))
        if t["states"][-1]["value"]!=pose and len(t["states"])<36:
            t["states"].append(dict(value=pose,ms=round(1000*elapsed)))
        if self.c.exit.is_set() or (action!="estop" and (pose in (6,16) or (pose==4 and action!="lie"))):
            self._finish("interrupted","机身状态异常或服务退出，请现场核对")
            return
        # Observed on 4.3.1 after Command 15: the onboard controller can
        # change from force stance through locomotion on its way down.
        # Keep watching only. Do not send a second command or hide the event.
        if action=="lie" and (pose==4 or second==4):
            t["stepping_seen"]=True
        if pose is None or second is None:
            t["warning"]="反馈曾中断"
        handle=fresh(ros,"handle")
        if any(abs(v)>.001 for k in ("linear","angular") for v in handle.get(k,())):
            t["warning"]="检测到手柄输入"
        if pose in FINAL[action] and second==pose and self.c.nav["state"][0]>self.start:
            self._settled=settled if settled is not None else now
            # .103 can report force stance before the physical transition
            # finishes. Require a fresh and sustained matching pair.
            settle_time = 3.3 if action=="stand" else .6
            if now-self._settled>=settle_time and (t["ack"]!="waiting" or elapsed>=10):
                t["final_pose"]=pose
                step={"stand":1,"lie":5}.get(action)
                observed=step is None or any(x["value"]==step for x in t["states"])
                ok=t["ack"]=="accepted" and observed and not t["warning"] and action!="estop"
                label=x30.STATES.get(pose,"未知")
                self._finish("confirmed" if ok else "observed",
                             ("主机已接受 · " if ok else "")+"两路姿态一致 · "+label+
                             (" · 曾上报踏步" if t.get("stepping_seen") else ""))
                return
        else:
            self._settled=None
        if elapsed>=14:
            self._finish("timeout","14 秒未确认稳定目标状态，未重试")
