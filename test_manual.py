"""Offline X30 manual control tests. Never construct an OS socket."""
import struct
import unittest
from x30_settings import PC_IP
from unittest.mock import Mock, patch

import manual


STAND = (0x21010202, 0)
FORCE = (0x2101020A, 0)
TOGGLE = (0x21010201, 0)
ESTOP = (0x21010C0E, 0)
NEUTRAL = [(code, 0) for code in (0x21010130, 0x21010131, 0x21010135)]
ARM = dict(action="arm", confirmed=True, manualConfirmed=True)


class FakeWriter:
    def __init__(self):
        self.frames = []
        self.closed = 0
        self.fail = False

    def send(self, idx, code, value):
        if self.fail:
            raise OSError("offline test")
        if idx != 3:
            raise AssertionError("unexpected interface")
        self.frames.append((code, value))

    def close(self):
        self.closed += 1


def readings():
    def sample(**values):
        return dict(age_ms=1, online=True, data=values)

    return dict(
        state=sample(value=0), mode=sample(value=0), gait=sample(value=0),
        errors=sample(value=0), lidar_errors=sample(value=0),
        imu=sample(acc_m_s2=(0., 0., 9.81), omega_rad_s=(0., 0., 0.)),
        joints=sample(position=[.1] * 12, velocity=[0.] * 12),
        battery_state=sample(level=43, voltage=71, protected_state=0, current_raw=-1,
                             temperatures=(28., 29., 28.5)),
        motor_temp=sample(value=[29.] * 12), driver_temp=sample(value=[25.] * 12),
        charge_manager=sample(value=0),
        odom=sample(child_frame="base_link", linear=(0., 0., 0.), angular=(0., 0., 0.)),
        handle=sample(linear=(0., -0., 0.), angular=(0., 0., -0.)),
    )


class ManualTests(unittest.TestCase):
    def setUp(self):
        # Defense in depth: even accidental construction of UdpWriter cannot
        # reach a real socket. The framing test replaces this with a Mock.
        disabled = patch.object(manual, "socket")
        self.net = disabled.start()
        self.addCleanup(disabled.stop)
        self.net.socket.side_effect = AssertionError("network disabled")
        self.t = 100.
        clock = patch.object(manual, "monotonic", lambda: self.t)
        clock.start()
        self.addCleanup(clock.stop)
        self.ros = readings()
        self.writer = FakeWriter()
        self.frames = self.writer.frames
        self.hub = manual.ManualHub(lambda: self.ros, self.writer)
        # Drive the actual watchdog code with a deterministic clock. No
        # detached worker and no sleeps, including on failure paths.
        self.hub._thread = Mock()
        self.hub._thread.is_alive.return_value = True
        self.hub.start()
        self.hub.route(True, 3)
        self.seq = 0
        self.lease = ""
        self.addCleanup(self.hub.stop)

    def tick(self, seconds=.005):
        self.t += seconds
        self.hub._check(self.t, transmit=True)

    def run_watchdog_once(self, seconds):
        self.t += seconds
        with patch.object(self.hub._done, "wait", side_effect=[False, True]):
            self.hub._loop()

    def pose(self, value):
        self.ros["state"]["data"]["value"] = value
        self.tick()

    def send(self, action, **options):
        self.seq += 1
        obj = dict(action=action, lease=self.lease, seq=self.seq, **options)
        return self.hub.command(obj)["ok"]

    def arm(self, pose=0):
        self.pose(pose)
        self.tick(.36)
        response = self.hub.command(ARM)
        self.assertTrue(response["ok"], self.hub.snapshot())
        self.lease, self.seq = response["lease"], 0
        self.assertNotIn("lease", self.hub.snapshot())

    def settle(self, goal):
        self.pose(goal)
        for _ in range(3):
            self.tick(.12)
            if self.hub.snapshot()["armed"]:
                self.assertTrue(self.send("heartbeat"))
        self.assertFalse(self.hub.snapshot()["pending"])

    def test_client_foreground_single_owner_separate_counter(self):
        h=self.hub
        h.posture_only=h.client_profile=True
        self.pose(0)
        self.tick(.4)
        self.assertNotIn("stand",h.snapshot()["allowed"])
        r=h.command(dict(action="client_open",confirmed=True))
        self.assertTrue(r["ok"])
        self.assertEqual(self.frames,[])
        self.assertFalse(h.command(dict(action="client_open",confirmed=True))["ok"])
        for i in range(1,6):
            self.tick(.18)
            self.assertTrue(h.command(dict(action="client_tick",client=r["client"],seq=i))["ok"])
        self.assertEqual(h.snapshot()["tx_count"],0)
        self.assertEqual(self.frames,[(0x21040001,0)]*2 + [(0x21020001,0)] + [(0x21040001,0)]*3)
        self.assertIn("stand",h.snapshot()["allowed"])
        request=dict(action="stand",confirmed=True,expected_pose=0,expected_tx=0)
        self.assertFalse(h.command(request)["ok"])
        self.assertTrue(h.command(dict(**request,client=r["client"]))["ok"])
        self.assertEqual(self.frames[-1],STAND)
        self.run_watchdog_once(.55)
        self.assertFalse(h.snapshot()["client_active"])
        self.assertFalse(h.command(dict(action="client_tick",client=r["client"],seq=6))["ok"])
        self.assertEqual(len(self.frames),7)

    def test_ordinary_page_cannot_start_terminal(self):
        self.hub.posture_only=True
        self.pose(0)
        self.tick(.4)
        self.assertFalse(self.hub.command(dict(action="client_open",confirmed=True))["ok"])
        self.assertEqual(self.frames,[])

    def test_posture_only_trace(self):
        self.hub.posture_only=True
        self.pose(0)
        self.tick(.4)
        self.assertEqual(set(self.hub.snapshot()["allowed"]),{"estop","stand"})
        request=dict(action="stand",confirmed=True,expected_pose=0,expected_tx=0)
        for bad in (dict(confirmed=False),dict(expected_tx=-1),dict(expected_pose=2),
                    dict(action="lie"),dict(action="step"),dict(action="arm"),dict(action="move")):
            self.assertFalse(self.hub.command({**request,**bad})["ok"])
        self.assertEqual(self.frames,[])
        self.assertTrue(self.hub.command(request)["ok"])
        self.assertFalse(self.hub.command(request)["ok"])
        self.pose(1)
        self.settle(2)
        t=self.hub.snapshot()["transition"]
        self.assertEqual(t["result"],"confirmed")
        self.assertEqual([s["value"] for s in t["states"]],[0,1,2])
        self.assertTrue(self.hub.command(dict(action="lie",confirmed=True,expected_pose=2,expected_tx=1))["ok"])
        self.pose(5)
        self.settle(0)
        self.assertFalse(self.hub.command(request)["ok"])
        self.assertEqual(self.frames,[STAND,STAND])
        self.assertFalse(self.hub.snapshot()["armed"])

    def test_posture_only_reject_stale_and_no_retry_on_timeout(self):
        self.hub.posture_only=True
        self.pose(0)
        self.tick(.4)
        req=dict(action="stand",confirmed=True,expected_pose=0,expected_tx=0)
        self.ros["state"]["age_ms"]=3000
        self.assertFalse(self.hub.command(req)["ok"])
        self.ros["state"]["age_ms"]=2
        self.pose(0)
        self.tick(.4)
        self.assertTrue(self.hub.command(req)["ok"])
        self.tick(8.1)
        self.assertEqual(self.hub.snapshot()["transition"]["result"],"timeout")
        self.assertFalse(self.hub.command(req)["ok"])
        self.assertEqual(self.frames,[STAND])

    def stepping(self):
        self.arm(3)
        self.assertTrue(self.send("step"))
        self.settle(4)
        self.assertEqual(self.frames, [TOGGLE])
        self.assertIn("move", self.hub.snapshot()["allowed"])

    def moving(self):
        self.stepping()
        self.assertTrue(self.send("move", direction="forward"))
        self.tick()
        self.assertEqual(self.frames[-1], (0x21010130, 1092))

    def test_posture_writer_single_datagram_offline(self):
        self.net.socket.side_effect = None
        sock = self.net.socket.return_value
        sock.send.return_value = 12
        self.hub._writer=manual.UdpWriter()
        self.hub.posture_only=True
        self.pose(0)
        self.tick(.4)
        self.net.socket.assert_not_called()
        req=dict(action="stand",confirmed=True,expected_pose=0,expected_tx=0)
        self.assertTrue(self.hub.command(req)["ok"])
        self.tick(.3)
        self.assertFalse(self.hub.command(req)["ok"])
        self.settle(2)
        sock.bind.assert_called_once_with((PC_IP,0))
        sock.connect.assert_called_once_with(("192.168.1.103",43893))
        sock.send.assert_called_once_with(bytes.fromhex("02 02 01 21 00 00 00 00 00 00 00 00"))
        sock.close.assert_called_once()

    def test_socket_framing_uses_only_stub(self):
        self.net.socket.side_effect = None
        self.net.IP_UNICAST_IF = 31
        sock = self.net.socket.return_value
        sock.send.return_value = 12
        writer = manual.UdpWriter()
        self.net.socket.assert_not_called()
        writer.send(3, 0x21010130, -8737)
        writer.send(3, *TOGGLE)
        self.net.socket.assert_called_once_with(self.net.AF_INET, self.net.SOCK_DGRAM)
        sock.setsockopt.assert_called_once_with(self.net.IPPROTO_IP, 31, b"\0\0\0\3")
        sock.bind.assert_called_once_with((PC_IP, 0))
        sock.connect.assert_called_once_with(("192.168.1.103", 43893))
        packets = [call.args[0] for call in sock.send.call_args_list]
        self.assertEqual(packets[0], struct.pack("<IiI", 0x21010130, -8737, 0))
        self.assertEqual(packets[1], bytes.fromhex("01 02 01 21 00 00 00 00 00 00 00 00"))
        sock.send.return_value = 11
        with self.assertRaises(OSError):
            writer.send(3, *TOGGLE)
        self.assertEqual(sock.send.call_count, 3)
        writer.close()
        writer.close()
        sock.close.assert_called_once()

    def test_observation_arm_heartbeat_disarm_no_output(self):
        self.assertFalse(self.hub.command(ARM)["ok"])
        self.tick(.36)
        for key in ("confirmed", "manualConfirmed"):
            for val in (False, None, 1, "true"):
                self.assertFalse(self.hub.command({**ARM, key: val})["ok"])
        self.assertTrue(self.send("speed", speed=.12))
        self.arm()
        for _ in range(6):
            self.hub.snapshot()
            self.tick(.1)
            self.assertTrue(self.send("heartbeat"))
        self.assertTrue(self.send("disarm"))
        self.hub.stop()
        self.assertFalse(self.hub.snapshot()["allowed"])
        self.assertEqual(self.frames, [])
        self.net.socket.assert_not_called()

    def test_no_control_without_lease_or_fresh_sequence(self):
        self.tick()
        self.tick(.36)
        for action in ("stand", "lie", "step", "force", "zero", "move", "heartbeat", "stop"):
            self.assertFalse(self.send(action, confirmed=True))
        self.arm()
        self.assertFalse(self.hub.command(ARM)["ok"])
        self.assertTrue(self.send("heartbeat"))
        for seq in (0, self.seq, -1, None, True, 1.2, 2**53):
            self.assertFalse(self.hub.command(dict(action="stand", lease=self.lease, seq=seq))["ok"])
        self.assertFalse(self.hub.command(dict(action="stand", lease="other", seq=33))["ok"])
        old = self.lease
        self.assertTrue(self.send("disarm"))
        self.arm()
        self.assertNotEqual(self.lease, old)
        self.assertFalse(self.hub.command(dict(action="stand", lease=old, seq=99))["ok"])
        self.assertEqual(self.frames, [])

    def test_never_arm_from_external_step_transition_estop_or_rl(self):
        for pose in (1, 4, 5, 6, 7, 16, -1):
            self.pose(pose)
            self.tick(.36)
            self.assertFalse(self.hub.command(ARM)["ok"])
            self.assertFalse(self.send("stop", confirmed=True))
        self.assertEqual(self.frames, [])

    def test_motion_event_stays_blocked_and_force_can_request_lie(self):
        self.pose(3)
        self.tick(.36)
        self.ros["errors"] = dict(connected=True, online=False, data=None, publisher="/receiver",
                                         last_event={"value":0x0BAA0003})
        self.assertIn("0x0BAA0003", self.hub.snapshot()["reason"])
        self.assertFalse(self.hub.command(ARM)["ok"])
        self.ros["errors"]["last_event"]["value"] = 0
        self.ros["errors"]["connected"] = False
        self.assertFalse(self.hub.command(ARM)["ok"])
        self.ros["errors"]["connected"] = True
        self.arm(3)
        self.assertTrue(self.send("lie"))
        self.assertEqual(self.frames, [STAND])

    def test_lidar_advisory_only_for_manual_even_when_current_or_disconnected(self):
        event = dict(connected=True, online=False, data=None, publisher="/livox_lidar_publisher2",
                     last_event={"value": 0x0BAA0003})
        self.ros["lidar_errors"] = event
        self.ros["imu"] = self.ros["joints"] = dict(enabled=False, online=False)
        self.assertIn("0x0BAA0003", manual.event_warning(self.ros))
        self.arm()
        self.assertTrue(self.send("disarm"))
        self.assertEqual(self.frames, [])
        event.update(online=True, data={"value": 0x0BAA0003})
        self.assertIn("0x0BAA0003", manual.event_warning(self.ros))
        self.arm()
        self.assertTrue(self.send("disarm"))
        event.update(connected=False,online=False,data=None)
        self.assertIn("雷达事件通道未连接",manual.event_warning(self.ros))
        self.arm()
        self.assertTrue(self.send("disarm"))
        del self.ros["lidar_errors"]
        self.arm()
        self.assertTrue(self.send("disarm"))
        event.update(online=False, data=None)
        self.ros["errors"] = dict(connected=True, online=False, publisher="/receiver",
                                  last_event={"value": 12})
        self.assertFalse(self.hub.command(ARM)["ok"])
        self.assertEqual(self.frames, [])

    def test_lidar_cannot_cancel_held_motion_or_prevent_release_and_stop(self):
        self.moving()
        self.ros["lidar_errors"] = dict(connected=True, online=True, publisher="/livox_lidar_publisher2",
                                      data={"value":0x0BAA0003},last_event={"value":0x0BAA0003})
        self.run_watchdog_once(.021)
        self.assertTrue(self.hub.snapshot()["armed"])
        self.assertEqual(self.frames[-2:], [(0x21010130,1092)]*2)
        self.ros["lidar_errors"]["connected"] = False
        self.assertTrue(self.send("zero"))
        self.assertTrue(self.send("stop",confirmed=True))
        self.assertEqual(self.frames[-4:], [*NEUTRAL,TOGGLE])
        self.assertEqual(self.hub.snapshot()["tx_count"],len(self.frames))
        self.settle(2)
        self.assertIn("已读到停步",self.hub.snapshot()["last"])
        self.assertFalse(self.hub.snapshot()["armed"])

    def test_stand_already_in_force_allows_step_without_extra_toggle(self):
        self.arm()
        self.assertTrue(self.send("stand"))
        self.pose(1)
        self.settle(3)
        self.assertIn("step",self.hub.snapshot()["allowed"])
        self.assertNotIn("force",self.hub.snapshot()["allowed"])
        self.assertEqual(self.frames,[STAND])

    def test_unexpected_step_after_stand_is_not_owned(self):
        self.arm()
        self.assertTrue(self.send("stand"))
        self.pose(4)
        self.assertFalse(self.hub.snapshot()["armed"])
        self.assertFalse(self.send("move", direction="forward"))
        self.assertEqual(self.frames,[STAND])

    def test_all_transitions_wait_for_stable_feedback(self):
        self.arm()
        self.assertFalse(self.send("force"))
        self.assertFalse(self.send("step"))
        self.assertFalse(self.send("lie"))
        self.assertTrue(self.send("stand"))
        self.assertFalse(self.send("stand"))
        self.pose(1)
        self.assertFalse(self.send("force"))
        self.settle(2)
        self.assertTrue(self.send("force"))
        self.assertFalse(self.send("step"))
        self.settle(3)
        self.assertFalse(self.send("move", direction="turn_left"))
        self.assertTrue(self.send("step"))
        self.assertFalse(self.send("step"))
        self.settle(4)
        self.assertFalse(self.send("lie"))
        self.assertFalse(self.send("stop"))
        self.assertEqual(self.frames, [STAND, FORCE, TOGGLE])
        self.assertTrue(self.send("stop", confirmed=True))
        self.assertFalse(self.send("stop", confirmed=True))
        self.settle(3)
        self.assertFalse(self.hub.snapshot()["armed"])
        self.assertEqual(self.frames, [STAND, FORCE, TOGGLE, *NEUTRAL, TOGGLE])
        self.pose(2)
        self.arm(2)
        self.assertTrue(self.send("lie"))
        self.pose(5)
        self.settle(0)
        self.assertEqual(self.frames[-1], STAND)

    def test_toggle_not_resent_after_timeout(self):
        self.arm()
        self.assertTrue(self.send("stand"))
        for _ in range(39):
            self.tick(.20)
            self.assertTrue(self.send("heartbeat"))
            self.assertFalse(self.send("stand"))
        self.tick(.22)
        self.assertFalse(self.hub.snapshot()["armed"])
        self.assertFalse(self.send("stand"))
        self.assertEqual(self.frames, [STAND])

    def test_disarm_does_not_cancel_an_unconfirmed_toggle(self):
        self.arm(3)
        self.assertTrue(self.send("step"))
        self.assertTrue(self.send("disarm"))
        self.tick(.5)
        self.assertFalse(self.hub.command(ARM)["ok"])
        self.assertFalse(self.send("step"))
        self.assertEqual(self.hub.snapshot()["pending"], "step")
        self.settle(4)
        self.assertFalse(self.hub.command(ARM)["ok"])
        self.assertEqual(self.frames, [TOGGLE])

    def test_disconnect_and_reconnect_while_waiting_never_resend(self):
        self.arm()
        self.assertTrue(self.send("stand"))
        self.hub.route(False, 0)
        self.tick()
        self.assertFalse(self.hub.snapshot()["armed"])
        self.assertFalse(self.send("estop", confirmed=True))
        self.hub.route(True, 3)
        self.tick()
        self.tick(.40)
        self.assertFalse(self.hub.command(ARM)["ok"])
        self.assertEqual(self.hub.snapshot()["pending"], "stand")
        self.settle(2)
        self.assertEqual(self.frames, [STAND])

    def test_speed_validation_signed_axis_and_neutral(self):
        self.stepping()
        for v in (None, False, .049, .20 + .001, -.2, "0.2", float("nan"), .055):
            self.assertFalse(self.send("speed", speed=v))
        self.assertTrue(self.send("speed", speed=.20))
        self.assertFalse(self.send("move", direction=[]))
        for name, code, value in [
            ("forward", 0x21010130, 4368), ("back", 0x21010130, -8737),
            ("left", 0x21010131, -17475), ("right", 0x21010131, 17475),
            ("turn_left", 0x21010135, -14563), ("turn_right", 0x21010135, 14563),
        ]:
            with self.subTest(direction=name):
                self.assertTrue(self.send("move", direction=name))
                self.tick(.021)
                self.assertEqual(self.frames[-1], (code, value))
                self.assertFalse(self.send("speed", speed=.05))
                self.assertFalse(self.send("move", direction="back" if name == "forward" else "forward"))
                self.assertTrue(self.send("zero"))
                self.assertEqual(self.frames[-3:], NEUTRAL)
                self.assertFalse(self.send("move", direction=name))
                self.tick(.13)
                self.assertTrue(self.send("heartbeat"))

    def test_pulse_period_and_immediate_release(self):
        self.moving()
        self.tick(.010)
        self.assertEqual(len(self.frames), 2)
        self.tick(.011)
        self.assertEqual(len(self.frames), 3)
        self.assertTrue(self.send("zero"))
        self.assertEqual(self.frames[3:], NEUTRAL)
        for _ in range(7):
            self.tick(.021)
        self.assertEqual(self.frames[3:], NEUTRAL * 6)
        self.assertTrue(self.hub.snapshot()["armed"])
        self.assertFalse(self.hub.snapshot()["direction"])

    def test_lost_pressed_signal_zeros_and_stops_once_even_with_heartbeats(self):
        self.moving()
        self.tick(.14)
        self.assertTrue(self.send("heartbeat"))
        self.tick(.135)
        self.assertFalse(self.hub.snapshot()["armed"])
        self.assertEqual(self.frames[-4:], [*NEUTRAL, TOGGLE])
        self.tick(.2)
        self.tick(.2)
        self.assertFalse(self.send("stop", confirmed=True))
        self.assertEqual(self.frames.count(TOGGLE), 2)

    def test_heartbeat_and_shutdown_stop_only_owned_stepping(self):
        self.stepping()
        self.tick(.33)
        self.assertEqual(self.frames, [TOGGLE, *NEUTRAL, TOGGLE])
        self.assertFalse(self.send("heartbeat"))
        self.hub.stop()
        self.assertEqual(self.frames.count(TOGGLE), 2)

    def test_shutdown_during_healthy_motion(self):
        self.moving()
        self.hub.stop()
        self.assertEqual(self.frames[2:], [*NEUTRAL, TOGGLE])
        self.hub.stop()
        self.assertEqual(self.frames.count(TOGGLE), 2)

    def test_switching_route_during_motion_locks_without_blind_stop(self):
        self.moving()
        before = self.frames.copy()
        self.hub.route(True, 4)
        self.tick(.4)
        self.hub.route(True, 3)
        self.tick(.4)
        self.assertFalse(self.hub.snapshot()["armed"])
        self.assertFalse(self.send("move", direction="forward"))
        self.assertEqual(self.frames, before)

    def test_stale_route_and_expired_lease(self):
        self.arm()
        self.tick(15.)
        self.assertFalse(self.hub.snapshot()["armed"])
        self.assertFalse(self.send("estop", confirmed=True))
        self.hub.route(True, 3)
        self.arm()
        for i in range(600):
            if i % 50 == 0:
                self.hub.route(True, 3)
            self.tick(.20)
            self.send("heartbeat")
        self.tick(.01)
        self.assertFalse(self.send("heartbeat"))
        self.assertFalse(self.hub.snapshot()["armed"])
        self.assertEqual(self.frames, [])

    def test_handle_input_wins_even_if_stop_was_requested(self):
        self.moving()
        before = self.frames.copy()
        self.ros["handle"]["data"]["angular"] = (0., 0., -.4)
        self.assertFalse(self.send("stop", confirmed=True))
        self.tick(.021)
        self.ros = readings()
        self.pose(4)
        self.tick(.4)
        self.assertFalse(self.hub.snapshot()["armed"])
        self.assertEqual(self.frames, before)

    def test_unsafe_or_unavailable_feedback_revokes_lease(self):
        for key, ttl in manual.MAX_MS.items():
            for field, value in (("age_ms", ttl), ("age_ms", -1), ("online", False), ("data", {})):
                with self.subTest(topic=key, field=field):
                    self.ros = readings()
                    self.hub.route(True, 3)
                    self.arm()
                    self.ros[key][field] = value
                    self.tick()
                    self.assertFalse(self.hub.snapshot()["armed"])
                    self.assertFalse(self.send("stand"))
        self.assertEqual(self.frames, [])

    def test_guard_rejects_individual_faults(self):
        for key, field, bad in [
            ("gait", "value", 1), ("mode", "value", 1), ("state", "value", 6),
            ("charge_manager", "value", 1), ("charge_manager", "value", 2),
            ("charge_manager", "value", 4), ("charge_manager", "value", 4103),
            ("battery_state", "voltage", 0), ("battery_state", "protected_state", 1),
            ("battery_state", "level", 20), ("battery_state", "temperatures", [50]),
            ("motor_temp", "value", [28.] * 11), ("motor_temp", "value", [28.] * 11 + [65.]),
            ("errors", "value", 1), ("errors", "value", 0x0BAA0003),
            ("handle", "linear", (0., .1, 0.)), ("handle", "angular", (0., 0., float("nan"))),
            ("handle", "linear", ()), ("odom", "child_frame", "map"),
            ("odom", "linear", (.041, .0, .0)), ("odom", "angular", (0., 0., .12)),
        ]:
            with self.subTest(topic=key, field=field, value=bad):
                self.ros = readings()
                self.hub.route(True, 3)
                self.arm()
                self.ros[key]["data"][field] = bad
                self.tick()
                self.assertFalse(self.hub.snapshot()["armed"])
                self.assertNotIn("arm", self.hub.snapshot()["allowed"])
        self.assertEqual(self.frames, [])

    def test_estop_explicit_once_while_telemetry_missing(self):
        self.ros = {}
        for confirmation in (False, 1, None):
            self.assertFalse(self.send("estop", confirmed=confirmation))
        self.assertTrue(self.send("estop", confirmed=True))
        self.assertFalse(self.send("estop", confirmed=True))
        self.tick(8.1)
        self.assertEqual(self.frames, [ESTOP])

    def test_estop_precedes_telemetry_failure_and_timeout_toggle(self):
        self.moving()
        before = self.frames.copy()
        self.t += .34
        with patch.object(self.hub,"_source",side_effect=ValueError("bad feedback")):
            self.assertTrue(self.send("estop",confirmed=True))
            self.assertFalse(self.send("estop",confirmed=True))
        self.assertEqual(self.frames,before+[ESTOP])
        self.assertFalse(self.hub.snapshot()["armed"])

    def test_unconfirmed_old_stop_does_not_toggle(self):
        self.stepping()
        command = dict(action="stop", lease=self.lease, seq=self.seq, confirmed=False)
        self.assertFalse(self.hub.command(command)["ok"])
        self.assertEqual(self.frames, [TOGGLE])
        self.assertTrue(self.send("stop", confirmed=True))
        self.assertEqual(self.frames, [TOGGLE, *NEUTRAL, TOGGLE])

    def test_local_send_failure_locks_and_does_not_retry(self):
        self.arm()
        self.writer.fail = True
        self.assertFalse(self.send("stand"))
        self.writer.fail = False
        self.tick(.12)
        self.assertFalse(self.send("stand"))
        self.assertFalse(self.hub.snapshot()["armed"])
        self.assertGreaterEqual(self.writer.closed, 1)
        self.assertEqual(self.frames, [])

    def test_watchdog_write_exception_never_resumes_motion(self):
        self.moving()
        before = self.frames.copy()
        self.writer.fail = True
        self.run_watchdog_once(.021)
        self.writer.fail = False
        self.run_watchdog_once(.021)
        self.assertFalse(self.hub.snapshot()["armed"])
        self.assertFalse(self.send("move", direction="forward"))
        self.assertEqual(self.frames, before)

    def test_watchdog_feedback_exception_preserves_unconfirmed_toggle(self):
        self.arm()
        self.assertTrue(self.send("stand"))
        with patch.object(self.hub, "_source", side_effect=ValueError("offline sample failure")):
            self.run_watchdog_once(.04)
        self.run_watchdog_once(.4)
        self.assertFalse(self.hub.snapshot()["armed"])
        self.assertFalse(self.hub.command(ARM)["ok"])
        self.assertEqual(self.hub.snapshot()["pending"], "stand")
        self.settle(2)
        self.assertEqual(self.frames, [STAND])

    def test_watchdog_outside_owner_never_toggles_physical_motion(self):
        self.arm(3)
        self.ros["state"]["data"]["value"] = 4
        self.run_watchdog_once(.02)
        self.run_watchdog_once(.4)
        self.assertFalse(self.hub.snapshot()["armed"])
        self.assertFalse(self.send("stop", confirmed=True))
        self.assertEqual(self.frames, [])

    def test_watchdog_blocks_axis_on_new_fault_before_first_pulse(self):
        self.stepping()
        self.assertTrue(self.send("move", direction="right"))
        self.ros["charge_manager"]["data"]["value"] = 1
        self.run_watchdog_once(.02)
        self.assertFalse(self.hub.snapshot()["armed"])
        self.assertEqual(self.frames, [TOGGLE])


if __name__ == "__main__":
    unittest.main()
