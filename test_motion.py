"""Offline safety and protocol tests. The module's socket factory is replaced."""
import socket
import struct
import threading
import time
import types
import unittest
from x30_settings import PC_IP
import xml.etree.ElementTree as ET
from unittest.mock import patch

import motion
import x30


class Wire:
    """No native socket. Record requests and supply fragmented test replies."""
    def __init__(self):
        self.errors = []
        self.frames = []
        self.interfaces = []
        self.connecting = threading.Event()
        self.connect_gate = threading.Event()
        self.reply_gate = threading.Event()
        self.connect_gate.set()
        self.reply_gate.set()

    def socket(self, family, kind):
        assert family == socket.AF_INET and kind == socket.SOCK_STREAM
        return Stream(self)


class Stream:
    def __init__(self, wire):
        self.wire = wire
        self.buffer = bytearray()
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def setsockopt(self, level, opt, value):
        if level == socket.IPPROTO_IP:
            assert opt == getattr(socket, "IP_UNICAST_IF", 31)
            self.idx = struct.unpack("!I", value)[0]

    def bind(self, src):
        self.src = src

    def settimeout(self, seconds):
        self.timeout = seconds

    def connect(self, dest):
        self.wire.interfaces.append((self.idx, self.src, dest))
        self.wire.connecting.set()
        if not self.wire.connect_gate.wait(self.timeout):
            raise socket.timeout()

    def sendall(self, data):
        assert not self.closed
        magic, size, seq = x30.HEADER.unpack_from(data)
        assert magic == x30.SYNC and size == len(data) - 16
        xml = ET.fromstring(data[16:])
        assert xml.tag == "PatrolDevice" and xml.findtext("Type") == "2"
        cmd = int(xml.findtext("Command"))
        self.wire.frames.append((cmd, xml.findtext("Items/Value")))
        fault = self.wire.errors.pop(0) if self.wire.errors else ""
        if fault == "write":
            raise OSError("test write")
        if fault == "eof":
            self.close()
            return
        if fault == "timeout":
            return
        if fault == "xml":
            self.buffer.extend(x30.HEADER.pack(x30.SYNC, 4, seq) + b"oops")
            return
        code = 1 if fault == "code" else 0
        path = f"<Items><ErrorCode>{code}</ErrorCode></Items>"
        self.buffer.extend(x30.frame(1 if fault == "type" else 2, 999 if fault == "cmd" else cmd,
                                    path, seq + 1 if fault == "seq" else seq))

    def recv(self, n):
        if self.closed:
            return b""
        if not self.wire.reply_gate.wait(self.timeout):
            raise socket.timeout()
        if not self.buffer:
            time.sleep(.002)
            raise socket.timeout()
        n = min(n, 7)
        data = bytes(self.buffer[:n])
        del self.buffer[:n]
        return data

    def close(self):
        self.closed = True


def wait_until(condition):
    until = time.monotonic() + .7
    while not condition():
        if time.monotonic() >= until:
            raise AssertionError("Expected event did not occur")
        time.sleep(.002)


class MotionTests(unittest.TestCase):
    def setUp(self):
        self.wire = Wire()
        offline = types.SimpleNamespace(**vars(socket))
        offline.socket = self.wire.socket
        offline.create_connection = None
        fake = patch.object(motion, "socket", offline)
        fake.start()
        self.addCleanup(fake.stop)
        self.hub = motion.MotionHub()
        self.addCleanup(self.hub.stop)
        self.hub.start()
        self.hub.route(True, 25)
        self.data = {
            "state": dict(MotionState="0", ControlMode="0", Electricity="40", Speed="-0.00001152",
                          ChargeState="0", OnDockState="0", GaitState="0", MotorState="0", Location="0",
                          MapUpdateState="0"),
            "battery": dict(BatteryLevel="40", ProtectedState="0", BatteryTemperature="35"),
            "task": dict(Value="0", Status="0", ErrorCode="0"),
            "motors": {k: "28.190001" for k in motion.MOTORS},
            "obstacle": dict(ObsState="0")
        }
        self.fresh()
        self.lease = None
        self.seq = 0

    def fresh(self, pose=0):
        self.data["state"]["MotionState"] = str(pose)
        for kind, item in self.data.items():
            self.hub.update(kind, item)

    def arm(self, pose=0):
        # A stepping controller must have started that step itself.
        self.fresh(3 if pose == 4 else pose)
        response = self.hub.command(dict(action="arm", confirmed=True))
        self.assertTrue(response["ok"], self.hub.snapshot())
        self.lease, self.seq = response["lease"], 0
        self.assertNotIn("lease", self.hub.snapshot())
        if pose == 4:
            self.assertTrue(self.send("step"))
            self.finish(4)
            self.assertEqual(self.wire.frames.pop(), (18, "-1"))
            self.wire.interfaces.clear()
            self.wire.connecting.clear()

    def send(self, action, **args):
        self.seq += 1
        return self.hub.command(dict(action=action, lease=self.lease, seq=self.seq, **args))["ok"]

    def finish(self, pose):
        self.wait_final()
        self.fresh(pose)
        self.assertEqual(self.hub.snapshot()["pending"], "")

    def wait_final(self):
        def idle():
            with self.hub._lock:
                return not self.hub._workers or (
                    self.hub._direction and self.hub._conn and not self.hub._acks)
        wait_until(idle)

    def test_begin_requires_force_and_only_steps_once(self):
        request = dict(action="begin", confirmed=True)
        for pose in (0, 1, 2, 4):
            self.fresh(pose)
            self.assertNotIn("begin", self.hub.snapshot()["allowed"])
            self.assertFalse(self.hub.command(request)["ok"])
        self.fresh(3)
        self.assertFalse(self.hub.command(dict(action="begin"))["ok"])
        self.assertEqual(self.wire.frames, [])
        self.assertIn("begin", self.hub.snapshot()["allowed"])
        self.lease = self.hub.command(request)["lease"]
        self.assertFalse(self.hub.command(request)["ok"])
        self.assertFalse(self.send("move", direction="forward"))
        self.finish(4)
        self.assertEqual(self.wire.frames, [(18, "-1")])
        self.assertIn("move", self.hub.snapshot()["allowed"])
        self.assertTrue(self.send("stop"))
        self.finish(3)
        self.assertEqual([c for c, _ in self.wire.frames], [18, 14])
        self.assertFalse(self.hub.snapshot()["armed"])

    def begin(self):
        self.fresh(3)
        self.lease = self.hub.command(dict(action="begin", confirmed=True))["lease"]
        self.finish(4)

    def test_no_idle_limit_or_retransmission_before_and_after_a_move(self):
        tick = time.monotonic()
        fake = patch.object(motion, "time", types.SimpleNamespace(monotonic=lambda: tick))
        fake.start()
        self.addCleanup(fake.stop)
        # Real thread/socket scheduling for the fake wire, virtual idle time.
        self.fresh(3)
        self.lease = self.hub.command(dict(action="begin", confirmed=True))["lease"]
        self.wait_final()
        tick += .02
        self.fresh(4)
        for phase in range(2):
            with self.hub._lock:
                for _ in range(1800):
                    tick += .10
                    self.hub.route(True,25)
                    self.fresh(4)
                    self.assertTrue(self.send("heartbeat"))
                m = self.hub.snapshot()
                self.assertTrue(m["continuous_step"])
                self.assertIsNone(m["expires_ms"])
                self.assertIn("move",m["allowed"])
            if phase == 0:
                self.assertEqual(self.wire.frames,[(18,"-1")])
                self.assertTrue(self.send("move",direction="forward"))
                self.wait_final()
                self.assertTrue(self.send("zero"))
                self.wait_final()
                tick += .02
                self.fresh(4)
        self.assertEqual([c for c,_ in self.wire.frames],[18,1,6])
        self.assertTrue(self.send("stop"))
        self.wait_final()
        tick += .02
        self.fresh(3)
        self.assertEqual([c for c,_ in self.wire.frames],[18,1,6,14])
        self.assertFalse(self.hub.snapshot()["continuous_step"])

    def test_continuous_step_still_stops_on_lost_page(self):
        self.begin()
        with self.hub._lock:
            self.hub._beat -= 1
            self.assertFalse(self.hub.snapshot()["armed"])
        self.finish(3)
        self.assertEqual([c for c,_ in self.wire.frames],[18,14])
        self.assertFalse(self.send("heartbeat"))

    def test_only_one_mild_navigation_spike_can_be_rechecked_while_stepping(self):
        from test_manual import readings
        self.begin()
        r=readings()
        r["state"]["data"]["value"]=4
        r["odom"]["step_velocity"]=(.006,.004,.001)
        self.hub._feedback=lambda:r
        self.data["state"]["Speed"]=".051"
        self.fresh(4)
        for _ in range(3):
            self.assertTrue(self.hub.snapshot()["armed"])
            self.assertNotIn("move",self.hub.snapshot()["allowed"])
        self.assertFalse(self.send("move",direction="forward"))
        self.data["state"]["Speed"]="0"
        self.fresh(4)
        self.assertIn("move",self.hub.snapshot()["allowed"])
        self.assertEqual(self.wire.frames,[(18,"-1")])
        self.data["state"]["Speed"]=".05"
        self.fresh(4)
        time.sleep(.002)
        self.fresh(4)
        self.assertFalse(self.hub.snapshot()["armed"])
        self.wait_final()
        self.assertEqual([c for c,_ in self.wire.frames],[18,14])

    def test_nav_spike_with_no_independent_estimate_stops_immediately(self):
        from test_manual import readings
        self.begin()
        r=readings()
        r["state"]["data"]["value"]=4
        self.hub._feedback=lambda:r
        self.data["state"]["Speed"]=".046"
        self.fresh(4)
        self.assertFalse(self.hub.snapshot()["armed"])
        self.wait_final()
        self.assertEqual([c for c,_ in self.wire.frames],[18,14])

    def test_step_recheck_does_not_wait_indefinitely_for_a_new_velocity(self):
        from test_manual import readings
        self.begin()
        r=readings()
        r["state"]["data"]["value"]=4
        r["odom"]["step_velocity"]=(0,0,0)
        self.hub._feedback=lambda:r
        self.data["state"]["Speed"]=".051"
        with self.hub._lock:
            self.fresh(4)
            self.assertTrue(self.hub.snapshot()["armed"])
            self.hub._check(self.hub._samples["state"][0]+.305)
            self.assertFalse(self.hub.snapshot()["armed"])
        self.wait_final()
        self.assertEqual([c for c,_ in self.wire.frames],[18,14])

    def test_step_recheck_never_masks_large_navigation_speed(self):
        from test_manual import readings
        self.begin()
        r=readings()
        r["state"]["data"]["value"]=4
        r["odom"]["step_velocity"]=(0,0,0)
        self.hub._feedback=lambda:r
        self.data["state"]["Speed"]=".10"
        self.fresh(4)
        self.assertFalse(self.hub.snapshot()["armed"])
        self.wait_final()
        self.assertEqual([c for c,_ in self.wire.frames],[18,14])

    def test_keyboard_renews_only_on_input_and_reports_release_sequence(self):
        self.arm(4)
        with self.hub._lock:
            self.hub._expires = time.monotonic() + 1
        self.assertTrue(self.send("heartbeat"))
        self.assertLessEqual(self.hub.snapshot()["expires_ms"], 1000)
        self.assertTrue(self.send("move", direction="turn_left"))
        self.wait_final()
        self.assertGreater(self.hub.snapshot()["expires_ms"], 119000)
        with self.hub._lock:
            self.hub._expires = time.monotonic() + 1
        self.assertTrue(self.send("move", direction="turn_left"))
        self.assertLessEqual(self.hub.snapshot()["expires_ms"], 1000)
        self.assertTrue(self.send("move", direction="turn_left", keyInput=True))
        self.assertGreater(self.hub.snapshot()["expires_ms"], 119000)
        self.assertEqual(self.hub.snapshot()["release_seq"], 0)
        self.assertTrue(self.send("zero"))
        self.finish(4)
        self.assertEqual(self.hub.snapshot()["release_seq"], self.seq)
        with self.hub._lock:
            self.hub._expires = time.monotonic() - 1
        self.assertFalse(self.hub.snapshot()["armed"])
        self.finish(3)
        self.assertEqual([c for c, _ in self.wire.frames], [3, 6, 14])

    @patch("dashboard.direct",return_value=True)
    def test_unified_begin_turn_clear_and_stop_with_both_feedback_sources(self, _):
        from dashboard import Console
        from test_manual import readings
        console = Console(gamepad=True)
        console.motion = self.hub  # Wire only, no network
        console.usb = dict(idx=25)
        console.quick_pose.route(25)
        body = readings()
        console.sensors.snapshot = self.hub._feedback = lambda: body
        self.data["battery"]["Voltage"] = "80"
        self.data["state"]["Location"] = "1"

        def report(pose):
            with self.hub._lock:
                body["state"]["data"]["value"] = pose
                self.fresh(pose)
                console.nav = {k: (time.monotonic(), 1, dict(items=v)) for k,v in self.data.items()}

        def settle(pose):
            self.wait_final()
            report(pose)
            self.assertNotIn("move", console.control_status()["allowed"])
            with self.hub._lock:
                self.hub._stable_from -= .3
            report(pose)

        report(3)
        self.assertNotIn("begin",console.control_status()["allowed"])
        console.quick_pose.stable -= 1
        req = dict(channel="tcp",action="begin",epoch=0,session=0,confirmed=True)
        self.lease = console.command(req)["lease"]
        self.data["state"]["ControlMode"] = "1"
        body["mode"]["data"]["value"] = 1
        settle(4)
        self.assertIn("move",console.control_status()["allowed"])
        for seq, (action, direction) in enumerate([("move","forward"),("zero",None),
                                                  ("move","turn_right"),("zero",None)],1):
            self.assertTrue(console.command(dict(channel="tcp",action=action,seq=seq,
                                                 lease=self.lease,direction=direction))["ok"])
            self.wait_final()
            if action=="zero":
                settle(4)
                self.assertEqual(console.control_status()["release_seq"],seq)
        self.assertTrue(console.command(dict(channel="tcp",action="stop",confirmed=True))["ok"])
        settle(3)
        self.assertFalse(console.control_status()["armed"])
        self.assertEqual([c for c, _ in self.wire.frames], [18, 1, 6, 4, 6, 14])

    def test_no_implicit_packets(self):
        self.assertFalse(self.hub.command(dict(action="arm", confirmed=1))["ok"])
        self.assertFalse(self.send("stand"))
        self.arm()
        self.assertFalse(self.send("step"))
        self.assertFalse(self.send("move", direction="forward"))
        self.assertFalse(self.hub.command(dict(action="stand", lease="other", seq=100))["ok"])
        self.assertFalse(self.hub.command(dict(action="stand", lease=self.lease, seq=self.seq))["ok"])
        self.assertTrue(self.send("disarm"))
        self.assertFalse(self.send("stand"))
        self.hub.stop()
        self.assertFalse(self.send("estop"))
        self.assertEqual(self.wire.interfaces, [])

    def test_state_machine(self):
        self.arm()
        self.assertTrue(self.send("stand"))
        self.wait_final()
        self.assertFalse(self.send("step"))
        self.fresh(1)
        self.assertEqual(self.hub.snapshot()["pending"], "stand")
        self.finish(2)
        self.assertFalse(self.send("stand"))
        self.assertFalse(self.send("step"))
        self.fresh(3)
        self.assertTrue(self.send("step"))
        self.finish(4)
        self.assertFalse(self.send("lie"))
        self.assertTrue(self.send("move", direction="forward"))
        self.wait_final()
        self.assertFalse(self.send("move", direction="back"))
        self.assertTrue(self.send("zero"))
        self.finish(4)
        self.assertTrue(self.send("stop"))
        self.finish(3)
        self.assertFalse(self.hub.snapshot()["armed"])
        self.arm(3)
        self.assertTrue(self.send("lie"))
        self.finish(0)
        self.assertEqual(self.wire.frames, [(16, "-1"), (18, "-1"), (1, "0.05"),
                                            (6, "-1"), (14, "-1"), (15, "-1")])
        for endpoint in self.wire.interfaces:
            self.assertEqual(endpoint, (25, (PC_IP, 0), ("192.168.1.106", 30000)))

    def test_all_axes_and_caps(self):
        for v in (None, True, -1, .001, .095, .21, "0.1", float("nan"), float("inf")):
            self.assertFalse(self.send("speed", speed=v))
        self.assertTrue(self.send("speed", speed=.20))
        self.arm(4)
        for direction, number in [("forward", 1), ("back", 2), ("turn_left", 3),
                                  ("turn_right", 4), ("left", 11), ("right", 12)]:
            self.assertTrue(self.send("move", direction=direction))
            self.wait_final()
            self.assertEqual(self.wire.frames[-1], (number, "0.08" if number >= 11 else "0.20"))
            self.assertFalse(self.send("speed", speed=.05))
            self.assertTrue(self.send("zero"))
            self.finish(4)
        self.assertFalse(self.send("move", direction=[]))

    def test_interlocks(self):
        for kind, key, bad in [
            ("state", "ChargeState", 1), ("state", "OnDockState", 1), ("state", "MotorState", 1),
            ("state", "MotionState", 1), ("state", "MotionState", 6), ("state", "MotionState", 7),
            ("state", "MotionState", 16), ("state", "ControlMode", -1), ("state", "Speed", .12),
            ("state", "Electricity", 20), ("state", "GaitState", 9), ("state", "Location", -1),
            ("state", "MapUpdateState", 1), ("task", "Status", 1), ("task", "Status", -1),
            ("task", "ErrorCode", 1), ("obstacle", "ObsState", 1), ("battery", "BatteryLevel", 20),
            ("battery", "ProtectedState", 1), ("battery", "BatteryTemperature", 50),
            ("motors", "RightBackKnee", 65), ("motors", "LeftBackHip", "nan"),
            ("motors", "RightFrontSway", None),
        ]:
            with self.subTest(key=key, value=bad):
                self.arm()
                self.hub.update(kind, {**self.data[kind], key: bad})
                self.assertFalse(self.hub.snapshot()["armed"])
                self.assertNotIn("arm", self.hub.snapshot()["allowed"])
        self.assertEqual(self.wire.frames, [])

    def test_stale_or_delayed_inputs(self):
        for kind, age in motion.MAX_AGE.items():
            self.arm()
            with self.hub._lock:
                self.hub._samples[kind] = (time.monotonic() - age, self.data[kind])
            self.assertFalse(self.send("heartbeat"))
            self.arm()
            self.hub.update(kind, self.data[kind], time.monotonic() - .4)
            self.assertFalse(self.hub.snapshot()["armed"])
            self.arm()
            self.hub.update(kind, None)
            self.assertFalse(self.hub.snapshot()["armed"])
        self.assertEqual(self.wire.frames, [])

    def test_route_removed_mid_connect_no_replay(self):
        self.arm(4)
        self.wire.connect_gate.clear()
        self.assertTrue(self.send("move", direction="left"))
        self.assertTrue(self.wire.connecting.wait(.1))
        self.hub.route(False, 0)
        self.assertFalse(self.send("stop"))
        self.assertFalse(self.send("estop"))
        self.hub.route(True, 25)
        self.assertFalse(self.hub.snapshot()["ready"])
        self.wire.connect_gate.set()
        self.wait_final()
        self.fresh(4)
        self.assertFalse(self.send("move", direction="left"))
        self.assertEqual(self.wire.frames, [])

    def test_overdue_heartbeat_cannot_renew(self):
        for key in ("_beat", "_expires", "_route_at"):
            self.hub.route(True, 25)
            self.arm()
            with self.hub._lock:
                setattr(self.hub, key, time.monotonic() - 130)
                self.assertFalse(self.send("heartbeat"))
                self.assertFalse(self.hub.snapshot()["armed"])
        self.assertFalse(self.wire.frames)

    def test_watchdog_stops_when_pressed_events_cease(self):
        self.arm(4)
        t = time.monotonic()
        self.assertTrue(self.send("move", direction="right"))
        self.wait_final()
        time.sleep(.12)
        self.assertTrue(self.send("heartbeat"))
        wait_until(lambda: len(self.wire.frames) == 3)
        self.assertLess(time.monotonic() - t, .35)
        self.assertEqual(self.wire.frames, [(12, "0.05"), (6, "-1"), (14, "-1")])
        self.assertFalse(self.send("heartbeat"))

    def test_hold_renews_only_latest_direction(self):
        self.arm(4)
        for _ in range(4):
            self.assertTrue(self.send("move", direction="turn_right"))
            time.sleep(.09)
        self.assertTrue(self.send("zero"))
        self.finish(4)
        self.assertTrue(self.hub.snapshot()["armed"])
        self.assertEqual(self.wire.frames, [(4, "0.05"), (4, "0.05"), (6, "-1")])
        self.assertEqual(len(self.wire.interfaces), 1)

    def test_loss_of_motion_ack_stops_without_replaying_axis(self):
        self.arm(4)
        self.wire.errors.append("timeout")
        self.assertTrue(self.send("move", direction="forward"))
        self.wait_final()
        self.assertFalse(self.hub.snapshot()["armed"])
        self.assertEqual(self.wire.frames, [(1, "0.05"), (6, "-1"), (14, "-1")])
        self.assertEqual(len(self.wire.interfaces), 2)

    def test_shutdown_releases_held_direction(self):
        self.arm(4)
        self.assertTrue(self.send("move", direction="forward"))
        self.wait_final()
        self.hub.stop()
        self.assertEqual(self.wire.frames, [(1, "0.05"), (6, "-1"), (14, "-1")])
        self.assertFalse(self.hub.snapshot()["allowed"])

    def test_stale_pose_and_disarm_cannot_bypass_stand_feedback(self):
        self.arm()
        before = time.monotonic()
        self.assertTrue(self.send("stand"))
        self.wait_final()
        self.assertTrue(self.send("disarm"))
        self.hub.update("state", dict(self.data["state"], MotionState="2"), before)
        self.assertNotIn("arm", self.hub.snapshot()["allowed"])
        self.finish(2)
        self.arm(3)
        self.assertTrue(self.send("step"))
        self.finish(4)
        self.assertEqual(self.wire.frames, [(16, "-1"), (18, "-1")])

    def test_disarm_while_holding_blocks_late_move(self):
        self.arm(4)
        self.assertTrue(self.send("move", direction="left"))
        self.wait_final()
        old = self.lease
        self.assertTrue(self.send("disarm"))
        self.finish(3)
        self.arm(3)
        self.assertNotEqual(self.lease, old)
        late = dict(action="move", direction="left", seq=999, lease=old)
        self.assertFalse(self.hub.command(late)["ok"])
        self.assertEqual(self.wire.frames, [(11, "0.05"), (6, "-1"), (14, "-1")])

    def test_release_before_connect_cancels_motion(self):
        self.arm(4)
        self.wire.connect_gate.clear()
        self.assertTrue(self.send("move", direction="back"))
        self.assertTrue(self.wire.connecting.wait(.1))
        self.assertTrue(self.send("zero"))
        self.wire.connect_gate.set()
        self.finish(4)
        self.assertEqual(self.wire.frames, [(6, "-1")])

    def test_release_while_waiting_for_previous_ack(self):
        self.arm(4)
        self.wire.reply_gate.clear()
        self.assertTrue(self.send("move", direction="back"))
        wait_until(lambda: self.wire.frames)
        self.assertTrue(self.send("zero"))
        self.assertEqual(self.wire.frames, [(2, "0.05"), (6, "-1")])
        self.assertEqual(len(self.wire.interfaces), 1)
        self.wire.reply_gate.set()
        self.finish(4)

    def test_ack_validation(self):
        self.assertGreater(motion.ACK_LIMIT["stand"], 9)
        with patch.dict(motion.ACK_LIMIT, stand=.16):
            self.check_bad_ack()

    def check_bad_ack(self):
        for issue in ("seq", "type", "cmd", "code", "xml", "write", "eof", "timeout"):
            with self.subTest(issue=issue):
                self.arm()
                self.wire.errors.append(issue)
                self.assertTrue(self.send("stand"))
                self.wait_final()
                self.assertFalse(self.hub.snapshot()["armed"])
                self.assertFalse(self.send("stand"))
                self.assertNotIn("arm", self.hub.snapshot()["allowed"])
                with self.hub._lock:
                    self.hub._requested -= 15
                    self.hub._check(time.monotonic())
        self.assertEqual(self.wire.frames, [(16, "-1")] * 8)

    def test_fault_while_stepping(self):
        self.arm(4)
        self.assertTrue(self.send("move", direction="forward"))
        self.wait_final()
        self.hub.update("obstacle", dict(ObsState="1"))
        self.wait_final()
        self.assertEqual(self.wire.frames, [(1, "0.05"), (6, "-1"), (14, "-1")])
        self.assertFalse(self.hub.snapshot()["armed"])

    def test_physical_takeover_does_not_reassert_control(self):
        self.arm(4)
        self.assertTrue(self.send("move", direction="forward"))
        self.wait_final()
        self.hub.update("state", dict(self.data["state"], ControlMode=1))
        self.hub.update("state", dict(self.data["state"], ControlMode=0))
        self.assertFalse(self.hub.snapshot()["armed"])
        self.wait_final()
        self.assertEqual(self.wire.frames, [(1, "0.05")])

    def test_stop_and_estop_available_without_lease(self):
        self.hub.update("state", None)
        self.assertTrue(self.send("stop"))
        self.wait_final()
        self.assertTrue(self.send("estop"))
        self.wait_final()
        self.assertFalse(self.send("stop"))
        self.assertEqual(self.wire.frames, [(14, "-1"), (13, "-1")])

    def test_estop_preempts_unacknowledged_step_and_invalidates_old_lease(self):
        self.arm(3)
        self.wire.reply_gate.clear()
        self.assertTrue(self.send("step"))
        wait_until(lambda:self.wire.frames)
        with self.hub._lock:
            self.hub._beat -= 1
            self.assertTrue(self.send("estop"))
        wait_until(lambda:len(self.wire.frames)==2)
        self.assertFalse(self.send("move",direction="forward"))
        self.assertFalse(self.send("stop"))
        self.assertEqual(self.wire.frames, [(18,"-1"), (13,"-1")])
        self.assertEqual(len(self.wire.interfaces),2)
        self.wire.reply_gate.set()
        self.finish(6)
        self.assertIn("急停状态",self.hub.snapshot()["last"])
        self.assertFalse(self.hub.snapshot()["armed"])

    def test_unowned_step_cannot_be_inherited(self):
        self.fresh(4)
        self.assertNotIn("arm",self.hub.snapshot()["allowed"])
        self.assertIn("stop",self.hub.snapshot()["allowed"])
        self.assertFalse(self.send("move",direction="right"))
        self.assertEqual(self.wire.frames,[])

    def test_stand_and_lie_on_431_without_map(self):
        from test_manual import readings
        r=readings()
        self.hub._feedback=lambda:r
        self.data["state"]["Location"]="1"
        self.arm()
        self.assertTrue(self.send("stand"))
        self.wait_final()
        for p in (1,2,3):
            with self.hub._lock:
                r["state"]["data"]["value"]=p
                self.fresh(p)
            self.assertNotIn("step",self.hub.snapshot()["allowed"])
        with self.hub._lock:
            self.hub._stable_from-=3.4
            self.assertIn("step",self.hub.snapshot()["allowed"])
        self.assertTrue(self.send("lie"))
        self.wait_final()
        for p in (4,5,0):
            r["state"]["data"]["value"]=p
            self.assertTrue(self.send("heartbeat"))
            self.fresh(p)
            self.assertNotIn("move",self.hub.snapshot()["allowed"])
        with self.hub._lock:
            self.hub._stable_from-=.3
            self.assertIn("stand",self.hub.snapshot()["allowed"])
        self.assertEqual(self.wire.frames, [(16,"-1"),(15,"-1")])

    def test_own_stepping_can_sway_but_continuous_yaw_is_not_stationary(self):
        from test_manual import readings
        r = readings()
        r["state"]["data"]["value"] = 3
        self.hub._feedback = lambda:r
        self.fresh(3)
        self.lease = self.hub.command(dict(action="begin",confirmed=True))["lease"]
        self.wait_final()
        with self.hub._lock:
            r["state"]["data"]["value"] = 4
            r["odom"]["data"].update(linear=(.045,0,0),angular=(0,0,.15))
            r["odom"]["step_velocity"] = None
            self.fresh(4)
            self.assertNotIn("move",self.hub.snapshot()["allowed"])
            r["odom"]["step_velocity"] = (0,0,-.003)
            self.fresh(4)
            self.hub._stable_from -= .3
            self.assertIn("move",self.hub.snapshot()["allowed"])
            r["odom"]["step_velocity"] = (0,0,.05)
            self.assertFalse(self.hub.snapshot()["armed"])
        self.wait_final()
        self.assertEqual([code for code,_ in self.wire.frames],[18,14])

    def test_zero_requires_new_steady_motion_and_does_not_hide_translation(self):
        from test_manual import readings
        self.arm(4)
        r = readings()
        r["state"]["data"]["value"] = 4
        r["odom"]["step_velocity"] = (0,0,0)
        self.hub._feedback = lambda:r
        self.assertTrue(self.send("move",direction="right"))
        self.wait_final()
        self.assertTrue(self.send("zero"))
        self.wait_final()
        with self.hub._lock:
            self.fresh(4)
            self.assertFalse(self.hub._stable_from)
            self.hub._sent -= .5
            r["odom"]["step_velocity"] = (0,.05,0)
            self.fresh(4)
            self.assertNotIn("move",self.hub.snapshot()["allowed"])
            r["odom"]["step_velocity"] = (0,0,0)
            r["odom"]["data"]["angular"] = (0,0,-.15)
            self.fresh(4)
            self.hub._stable_from -= .3
            self.assertIn("move",self.hub.snapshot()["allowed"])
            r["odom"]["data"]["angular"] = (0,0,.38)
            self.assertFalse(self.hub.snapshot()["armed"])

    def test_no_false_zero_during_sideways_or_yaw_motion(self):
        from test_manual import readings
        self.arm(4)
        r=readings()
        r["state"]["data"]["value"]=4
        self.hub._feedback=lambda:r
        self.assertTrue(self.send("move",direction="right"))
        self.wait_final()
        self.assertTrue(self.send("zero"))
        self.wait_final()
        for linear,yaw in ((.07,0),(0,.20),(0,.05)):
            r["odom"]["data"].update(linear=(0,linear,0),angular=(0,0,yaw))
            self.fresh(4)
            self.assertEqual(self.hub.snapshot()["pending"],"zero")
            self.assertTrue(self.send("heartbeat"))
        r["odom"]["data"].update(linear=(0,0,0),angular=(0,0,0))
        self.fresh(4)
        with self.hub._lock:
            self.hub._stable_from-=.3
            self.assertIn("move",self.hub.snapshot()["allowed"])
        r["handle"]["data"]["linear"]=(.1,0,0)
        self.assertFalse(self.hub.snapshot()["armed"])
        self.assertEqual(self.wire.frames,[(12,"0.05"),(6,"-1")])


if __name__ == "__main__":
    unittest.main()
