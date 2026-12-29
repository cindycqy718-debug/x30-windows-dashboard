"""Offline tests for the Windows ROS reader. No network or hardware required."""
import csv
import io
import zipfile
import json
import math
import struct
import time
import unittest
from unittest.mock import Mock, patch
import xmlrpc.client as rpc

import sensor_hub as s
from ros_read import pack


def header(frame=b"imu_link"):
    return struct.pack("<III", 17, 20, 31) + pack(frame)


def cloud_packet():
    # Match the 26-byte PointCloud2 layout observed on the X30.
    fields = [(b"x", 0, 7), (b"y", 4, 7), (b"z", 8, 7), (b"intensity", 12, 7),
              (b"tag", 16, 2), (b"line", 17, 2), (b"timestamp", 18, 8)]
    points = [(1., 2., 3., 51.), (1., 2., 3., 53.), (0., 0., 0., 0.),
              (float("nan"), 3., 2., 21.), (-2., 4., 7., 22.)]
    raw = header(b"lidar_link") + struct.pack("<III", 1, len(points), len(fields))
    raw += b"".join(pack(k) + struct.pack("<IBI", off, typ, 1) for k, off, typ in fields)
    raw += struct.pack("<BII", 0, 26, 26*len(points))
    raw += pack(b"".join(struct.pack("<4fBBd", *point, 1, 2, 4.) for point in points))
    return raw + b"\0"


class SensorDataTests(unittest.TestCase):
    def test_signed_stepping_velocity_preserves_drift_and_clears_on_dropouts(self):
        for bias in (0, .055, -.055):
            window = s.StepVelocity()
            for i in range(420):
                t = 1+i/200
                sway = math.sin(2*math.pi*1.85*t)
                v = dict(child_frame="base_link", stamp_ns=round(t*1e9),
                         linear=[.035*sway,bias-.02*sway,0],angular=[0,0,bias+.151*sway])
                window.add(v, t)
                if i < 185:
                    self.assertIsNone(window.value())
                if i >= 195:
                    vx,vy,wz = window.value()
                    self.assertAlmostEqual(vx,0,delta=.005)
                    self.assertAlmostEqual(vy,bias,delta=.005)
                    self.assertAlmostEqual(wz,bias,delta=.012)
            window.add(v,t+.2)
            self.assertIsNone(window.value())

    def test_step_history_is_never_shared_across_postures(self):
        h = s.SensorHub()
        now = time.monotonic()
        h._sample("state",dict(value=4),now)
        for i in range(220):
            h._sample("odom",dict(child_frame="base_link",stamp_ns=(i+1)*5000000,
                        linear=[0,0,0],angular=[0,0,.05]),now-1.095+i/200)
        self.assertAlmostEqual(h.snapshot()["odom"]["step_velocity"][2],.05)
        h._sample("state",dict(value=3),now)
        h._sample("state",dict(value=4),now)
        self.assertIsNone(h.snapshot()["odom"]["step_velocity"])

    def test_receiver_versions_and_untrusted_sources(self):
        for key, (topic, kind, _, prefer) in s.TOPICS.items():
            if prefer != "/receiver":
                continue
            for node in ("/receiver", "/transfer_receiver"):
                self.assertEqual(s._resolve_source(key, {topic:kind}, {topic:[node]}),
                                 (topic, node))
            for nodes in ([], ["/unknown"], ["/transfer_receiver", "/receiver"]):
                with self.assertRaises(ValueError):
                    s._resolve_source(key, {topic:kind}, {topic:nodes})
            with self.assertRaises(ValueError):
                s._resolve_source(key, {topic:"std_msgs/String"}, {topic:["/transfer_receiver"]})

    def test_event_sources_across_upgrade(self):
        shared, separate = "/error_state", "/lidar/error_state"
        livox, kind = "/livox_lidar_publisher2", "std_msgs/UInt32"
        old = ({shared:kind}, {shared:[livox, "/receiver"]})
        new = ({shared:kind, separate:kind},
               {shared:["/transfer_receiver"], separate:[livox]})
        self.assertEqual(s._resolve_source("errors", *old), (shared, "/receiver"))
        self.assertEqual(s._resolve_source("lidar_errors", *old), (shared, livox))
        self.assertEqual(s._resolve_source("errors", *new), (shared, "/transfer_receiver"))
        self.assertEqual(s._resolve_source("lidar_errors", *new), (separate, livox))
        hub = s.SensorHub()
        hub._catalog = new
        hub._expires = time.monotonic()+10
        hub._query = Mock(side_effect=["http://ysc:42200/", ["TCPROS", "ysc", 43201]])
        self.assertEqual(hub._lookup("lidar_errors"), 43201)
        hub._query.assert_called_with(42200, "requestTopic", separate, [["TCPROS"]])
        self.assertEqual(hub.snapshot()["lidar_errors"]["topic"], separate)
        with self.assertRaises(ValueError):
            s._resolve_source("lidar_errors", new[0], {separate:["/transfer_receiver"]})
        with self.assertRaises(ValueError):
            s._resolve_source("errors", old[0], {shared:[livox]})

    def test_battery_data_uses_ntc_and_preserves_integer_fields(self):
        # Only three of the four float slots are connected on this X30.
        raw = struct.pack("<Hh7H5BI4f", 81, -1, 2287, 2200, 30, 12475, 0, 0, 0,
                          36, 95, 127, 20, 3, 4, 35.5, 33.5, 33.25, float("nan"))
        data = s._parse(s.BATTERY_TYPE, raw)
        self.assertEqual(data, dict(level=95, voltage=81, current_raw=-1, cycles=30,
                                    protected_state=0, ntc=3, temperatures=(35.5, 33.5, 33.25)))
        json.dumps(data, allow_nan=False)
        for invalid in [raw[:12], raw[:-1], raw[:22]+bytes([5])+raw[23:],
                        raw[:22]+bytes([4])+raw[23:]]:
            with self.assertRaises(ValueError):
                s._parse(s.BATTERY_TYPE, invalid)

    def test_uptime_mileage_charge_and_handle(self):
        for key, fmt, value in (("mileage", "i", 776), ("mileage_total", "i", 2628630),
                                ("run_time", "q", 523), ("run_time_total", "q", 1923835),
                                ("motion_time", "q", 0), ("motion_time_total", "q", 658996),
                                ("charge_manager", "i", 0)):
            self.assertEqual(s._parse(s.TOPICS[key][1], struct.pack("<"+fmt, value)), {"value": value})
        h = s.SensorHub()
        self.assertIsNone(h.snapshot()["handle"]["data"])
        h._sample("handle", s._parse(s.TOPICS["handle"][1], bytes(48)), time.monotonic())
        self.assertEqual(h.snapshot()["handle"]["data"]["linear"], (0, 0, 0))
        self.assertTrue(h.snapshot()["handle"]["online"])

    def test_cloud_shape_and_validity(self):
        raw = cloud_packet()
        meta, packed = s._points(raw)
        self.assertEqual(meta, dict(seq=17, stamp_ns=20000000031, frame="lidar_link",
                                    points=5, unique=2, sent=2, has_intensity=True))
        self.assertEqual(struct.unpack("<8f", packed), (1, 2, 3, 51, -2, 4, 7, 22))
        with self.assertRaises(ValueError):
            s._points(raw[:-1])
        with patch.object(s, "MAX_CLOUD", 1):
            meta, packed = s._points(raw)
            self.assertEqual((meta["sent"], len(packed)), (1, 16))

    def test_cloud_big_endian_reordered_padded_rows(self):
        fields = [(b"z", 0), (b"y", 4), (b"x", 8)]
        raw = header() + struct.pack("<III", 2, 1, 3)
        raw += b"".join(pack(k) + struct.pack("<IBI", off, 7, 1) for k, off in fields)
        raw += struct.pack("<BII", 1, 12, 16)
        raw += pack(struct.pack(">3f4x3f4x", 3., 2., 1., 6., 5., 4.)) + b"\1"
        meta, packed = s._points(raw)
        self.assertFalse(meta["has_intensity"])
        self.assertEqual(struct.unpack("<8f", packed), (1, 2, 3, 0, 4, 5, 6, 0))

    def test_imu_and_odometry(self):
        v = math.sqrt(.5)
        quat = struct.pack("<4d", 0., 0., v, v)
        av = struct.pack("<3d", .1, -.2, .3)
        acc = struct.pack("<3d", 1., 2., 9.8)
        cov = bytes(9 * 8)
        imu = header() + quat + cov + av + cov + acc + cov
        data = s._parse("sensor_msgs/Imu", imu)
        self.assertAlmostEqual(data["rpy_deg"][2], 90)
        self.assertEqual(data["acc_m_s2"], (1, 2, 9.8))
        self.assertEqual(data["omega_rad_s"], (.1, -.2, .3))
        unavailable = header() + quat + struct.pack("<d", -1) + cov[8:] + av + cov + acc + cov
        self.assertIsNone(s._parse("sensor_msgs/Imu", unavailable)["rpy_deg"])
        self.assertIsNone(s._rpy((0., 0., 0., 0.)))
        odom = header(b"odom") + pack(b"base_link") + av + quat + bytes(288) + av*2 + bytes(288)
        data = s._parse("nav_msgs/Odometry", odom)
        self.assertEqual(data["child_frame"], "base_link")
        self.assertEqual(data["xyz"], (.1, -.2, .3))
        self.assertEqual(data["angular"], data["linear"])

    def test_twelve_joint_arrays(self):
        names = [f"{leg}_{axis}".encode() for leg in ("fl", "fr", "hl", "hr")
                 for axis in ("hipx", "hipy", "knee")]
        vectors = b"".join(struct.pack("<I12d", 12, *range(i, i+12)) for i in (0, 12, 24))
        raw = header(b"") + struct.pack("<I", 12) + b"".join(map(pack, names)) + vectors
        data = s._parse("sensor_msgs/JointState", raw)
        self.assertEqual(data["name"][-1], "hr_knee")
        self.assertEqual([data[k][-1] for k in ("position", "velocity", "effort")], [11, 23, 35])
        with self.assertRaises(ValueError):
            s._parse("sensor_msgs/JointState", raw.replace(b"fl_knee", b"fr_knee"))

    def test_temperature_arrays(self):
        motor = struct.pack("<III12f", 0, 0, 12, *([30.25]*12))
        self.assertEqual(s._parse("std_msgs/Float32MultiArray", motor)["value"], (30.25,)*12)
        driver = (struct.pack("<I", 1) + pack(b"motors") +
                  struct.pack("<IIII13B", 12, 12, 1, 13, 0, *range(30, 42)))
        parsed = s._parse("std_msgs/UInt8MultiArray", driver)
        self.assertEqual(parsed["value"], tuple(range(30, 42)))
        with self.assertRaises(ValueError):
            s._parse("std_msgs/UInt8MultiArray", struct.pack("<III", 0, 0, 0))
        with self.assertRaises(ValueError):
            s._parse("std_msgs/Float32", struct.pack("<f", float("nan")))


class SensorConnectionTests(unittest.TestCase):
    def test_battery_handshake_requires_known_schema(self):
        sock = Mock()
        for schema in ("another-schema", s.BATTERY_SCHEMA):
            payload = pack(("type=" + s.BATTERY_TYPE).encode()) + pack(("md5sum=" + schema).encode())
            sock.recv_into.side_effect = io.BytesIO(pack(payload)).readinto
            if schema == s.BATTERY_SCHEMA:
                self.assertIsInstance(s._handshake(sock, "/battery_state", s.BATTERY_TYPE), s.Reader)
            else:
                with self.assertRaises(ValueError):
                    s._handshake(sock, "/battery_state", s.BATTERY_TYPE)

    def test_event_reconnect_clears_old_data_and_transport_error(self):
        for key in ("errors", "lidar_errors"):
            h = s.SensorHub()
            h._sample(key, {"value": 123}, time.monotonic())
            h._samples[key]["error"] = "previously disconnected"
            with patch("sensor_hub.socket.socket"), patch("sensor_hub._handshake"), \
                    patch("sensor_hub.select.select", side_effect=TimeoutError):
                with self.assertRaises(TimeoutError):
                    h._read(key, 33000, False)
            state = h.snapshot()[key]
            self.assertIsNone(state["error"])
            self.assertIsNone(state["data"])
            self.assertIsNone(state["age_ms"])
            self.assertFalse(state["online"])
            self.assertEqual(state["last_event"]["value"], 123)

    def test_gap_estimate_tracks_window_and_wrap(self):
        h = s.SensorHub()
        t = time.monotonic()
        for dt, seq in ((-3, 0xfffffffe), (-2, 0xffffffff), (0, 2)):
            h._sample("imu", dict(seq=seq), t+dt)
        self.assertEqual(h.snapshot()["imu"]["seq_gaps"], 2)
        h._sample("imu", dict(seq=1), t)
        self.assertIsNone(h.snapshot()["imu"]["seq_gaps"])
        h.set_stream("imu", False)
        self.assertIsNone(h.snapshot()["imu"]["seq_gaps"])

    def test_stream_control_and_csv(self):
        h = s.SensorHub()
        self.assertFalse(h.history_zip())
        for key, flag in (("lidar", True), ("imu", 1), ("joints", "false")):
            with self.assertRaises(ValueError):
                h.set_stream(key, flag)
        stamp = 1798189896400894386
        data = dict(seq=10, stamp_ns=stamp, omega_rad_s=(1,2,3), acc_m_s2=(4,5,6))
        now = time.monotonic()
        h._sample("imu", data, now-12, pc_ns=stamp+5)
        self.assertFalse(h.history_zip())
        h._sample("imu", data, now, pc_ns=stamp+15)
        h._sample("joints", dict(seq=20, stamp_ns=stamp, name=["fl_knee"], position=[1.2],
                                 velocity=[.2], effort=[0]), now)
        with zipfile.ZipFile(io.BytesIO(h.history_zip())) as z:
            imu, = csv.DictReader(io.StringIO(z.read("imu.csv").decode()))
            joint, = csv.DictReader(io.StringIO(z.read("joints.csv").decode()))
            self.assertEqual(imu["ros_stamp_ns"], str(stamp))
            self.assertEqual(imu["pc_recv_unix_ns"], str(stamp+15))
            self.assertEqual(imu["omega_rad_s_y"], "2")
            self.assertEqual(joint["position_fl_knee_rad"], "1.2")
            self.assertEqual(joint["effort_fl_knee_Nm"], "0")
        sock = h._sockets["imu"] = Mock()
        h.set_stream("imu", False)
        sock.shutdown.assert_called_once()
        sock.close.assert_called_once()
        h._sample("imu", data, now)
        self.assertFalse(h.snapshot()["imu"]["enabled"])
        self.assertIsNone(h.snapshot()["imu"]["data"])
        self.assertTrue(h.snapshot()["joints"]["online"])
        h.set_stream("imu", True)
        self.assertTrue(h.snapshot()["imu"]["enabled"])
        self.assertIsNone(h.snapshot()["imu"]["data"])
        h.set_stream("joints", False)
        self.assertFalse(h.history_zip())
        h.stop()

    def test_history_limit_and_stop(self):
        h = s.SensorHub()
        now = time.monotonic()
        for i in range(s.HISTORY_LIMIT+1):
            h._sample("imu", dict(seq=i, stamp_ns=i), now)
        self.assertEqual(len(h._history["imu"]), s.HISTORY_LIMIT)
        self.assertEqual(h._history["imu"][0][2]["seq"], 1)
        h.stop()
        self.assertFalse(h.history_zip())

    def test_fixed_peer_and_read_only_xmlrpc(self):
        self.assertEqual(s._port("ysc", 40001), 40001)
        for peer in (("ysc", 80), ("other", 40001), (s.HOST, 65536)):
            with self.assertRaises(ValueError):
                s._port(*peer)
        with patch("sensor_hub.http.client.HTTPConnection") as conn:
            with self.assertRaises(ValueError):
                s._rpc("192.168.1.124", s.MASTER, "setParam")
            conn.assert_not_called()
            response = conn.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = rpc.dumps(([1, "ok", []],), methodresponse=True).encode()
            self.assertEqual(s._rpc("192.168.1.124", s.MASTER, "getPublishedTopics", ""), [])
            self.assertEqual(conn.call_args.args, (s.HOST, s.MASTER))
            self.assertEqual(conn.call_args.kwargs["source_address"], ("192.168.1.124", 0))
            conn.return_value.close.assert_called_once()

    def test_expires_when_no_samples_or_stopped(self):
        h = s.SensorHub()
        self.assertFalse(h.cloud())
        meta, payload = s._points(cloud_packet())
        h._sample("lidar", meta, time.monotonic(), payload)
        h._sample("state", {"value": 0}, time.monotonic())
        self.assertEqual(h.cloud(), payload)
        self.assertEqual(h.snapshot()["state"]["data"]["value"], 0)
        later = time.monotonic() + 5
        with patch("sensor_hub.time.monotonic", return_value=later):
            self.assertFalse(h.cloud())
            self.assertIsNone(h.snapshot()["state"]["data"])
            self.assertFalse(h.snapshot()["lidar"]["online"])
        h.set_lidar_hz(0)
        self.assertEqual(h.cloud(), b"")
        self.assertFalse(h.snapshot()["lidar"]["online"])
        with self.assertRaises(ValueError):
            h.set_lidar_hz(True)
        with self.assertRaises(ValueError):
            h.set_lidar_hz(7)
        h.stop()
        self.assertTrue(all(v["data"] is None for v in h.snapshot().values()))

    def test_idle_socket_closes_on_timeout(self):
        h = s.SensorHub()
        with patch("sensor_hub.socket.socket") as mock_socket:
            sock = mock_socket.return_value.__enter__.return_value
            reply = io.BytesIO(pack(pack(b"type=sensor_msgs/Imu")))
            def receive(buf):
                if n := reply.readinto(buf):
                    return n
                raise s.socket.timeout("idle")
            sock.recv_into.side_effect = receive
            with self.assertRaises(s.socket.timeout):
                h._read("imu", 33000, False)
            mock_socket.return_value.__exit__.assert_called_once()
            sock.bind.assert_called_once_with((h.local_ip, 0))
            sock.connect.assert_called_once_with((s.HOST, 33000))

    def test_master_offline_stops_and_can_recreate(self):
        with patch("sensor_hub._rpc", side_effect=OSError("offline")):
            for _ in range(2):
                h = s.SensorHub()
                h.start()
                try:
                    deadline = time.monotonic() + 2
                    while not h.snapshot()["imu"]["error"] and time.monotonic()<deadline:
                        time.sleep(.01)
                    snapshot = h.snapshot()
                    self.assertIn("offline", snapshot["imu"]["error"])
                    self.assertTrue(all(not state["online"] for state in snapshot.values()))
                    json.dumps(snapshot, allow_nan=False)
                finally:
                    h.stop()
                self.assertTrue(all(not t.is_alive() for t in h._threads))


if __name__ == "__main__":
    unittest.main()
