"""Run with python -B -m unittest -v. All network endpoints are loopback."""
import io
import tempfile
from pathlib import Path
import queue
import socket
import struct
import threading
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch
from xmlrpc.server import SimpleXMLRPCServer
import panel
import check_wlan
import guide_log
import ros_read
import x30


class Split:
    def __init__(self, data):
        self.f = io.BytesIO(data)

    def recv(self, n):
        return self.f.read(min(3, n))


class Offline(unittest.TestCase):
    @patch("guide_log.ADAPTER", "WLAN 2")
    @patch("guide_log.PC_IP", "192.168.1.124")
    def test_usb_wlan_route(self):
        r = dict(wifi_alias="WLAN 2", nic="WLAN 2", src="192.168.1.124", wlan=["192.168.1.124/24"],
                 dest="192.168.1.0/24", hop="0.0.0.0", gateway=None, x30=True, idx=3, target_ssid=True)
        self.assertTrue(guide_log.ready_usb(r))
        for override in (dict(nic="WLAN"), dict(nic="Meta"), dict(src="192.168.42.3"),
                         dict(target_ssid=False), dict(gateway="192.168.42.1"), dict(wifi_alias="WLAN")):
            self.assertFalse(guide_log.ready_usb(dict(r, **override)))
        with patch("guide_log.route", side_effect=[r,dict(r, nic="Meta")]), patch("subprocess.Popen") as proc:
            self.assertEqual(guide_log.run(lambda _: None, usb=True), 2)
            proc.assert_not_called()
        with patch("guide_log.route", return_value=r), patch("subprocess.Popen") as proc:
            proc.return_value.__enter__.return_value.wait.return_value = 0
            self.assertEqual(guide_log.run(lambda _: None, usb=True), 0)
            self.assertTrue(proc.call_args.args[0][-1].endswith("read_x30.py"))

    def test_robot_ap_route(self):
        r = dict(wlan=["192.168.42.2/24"], gateway="192.168.42.1",
                 nic="Meta", src="198.18.0.1", dest="0.0.0.0/0", idx=11,
                 x30=True, wifi_src="192.168.42.2", wifi_dest="0.0.0.0/0", wifi_next="192.168.42.1")
        with patch("check_wlan.route", return_value=r), patch("builtins.input",return_value="1"), \
                patch("check_wlan.query_tcp", return_value=True) as q:
            check_wlan.check(lambda _:None)
            q.assert_called_once()
            self.assertEqual(q.call_args.args[1:], ("192.168.42.2", 11))
        for current in (dict(r, x30=False), dict(r, wifi_next=None), dict(r, wifi_src="10.0.0.2")):
            with patch("check_wlan.route",return_value=current), patch("check_wlan.query_tcp") as q:
                check_wlan.check(lambda _:None)
                q.assert_not_called()
        with patch("check_wlan.route",side_effect=[r,dict(r,x30=False)]), \
                patch("builtins.input",return_value="1"),patch("check_wlan.query_tcp") as q:
            check_wlan.check(lambda _:None)
            q.assert_not_called()

    def test_single_socket(self):
        with patch("socket.socket") as ctor:
            s = check_wlan.connect_wifi("192.168.42.2", 11)
            self.assertEqual(s.setsockopt.call_args.args[-1], b"\x00\x00\x00\x0b")
            s.bind.assert_called_once_with(("192.168.42.2", 0))
            s.connect.assert_called_once_with(("192.168.1.106", 30000))
            s.connect.side_effect = TimeoutError()
            with self.assertRaises(TimeoutError):
                check_wlan.connect_wifi("192.168.42.2", 11)
            s.close.assert_called_once()

    def test_query_whitelist(self):
        for k, num in x30.QUERIES.items():
            data = x30.request(k, 7)
            self.assertEqual(struct.unpack("<4sHH8s", data[:16]),
                             (b"\xeb\x90\xeb\x90", len(data)-16, 7, bytes(8)))
            xml = ET.fromstring(data[16:])
            self.assertIn(num, (1002, 1007, 1008, 2001, 2002))
            self.assertEqual(xml.findtext("Type"), str(num))
            self.assertEqual(xml.findtext("Command"), "1")
            self.assertEqual(len(xml.find("Items")), 0)
        with self.assertRaises(KeyError):
            x30.request("move", 0)

    def test_split_and_coalesced(self):
        msg = x30.frame(1002, 1, "<Items><MotionState>0</MotionState><Electricity>84</Electricity></Items>", 7)
        peer = Split(msg*2)
        for _ in range(2):
            self.assertEqual(x30.reply(peer, "state", 7)["items"]["Electricity"], "84")
        for bad in (msg.replace(b"84", b"00"), b"bad!"+msg[4:], msg[:-4], x30.frame(0, 0, "<Items/>", 7)):
            with self.assertRaises((ValueError, EOFError)):
                x30.reply(Split(bad), "state", 7)
        with self.assertRaises(ValueError):
            x30.reply(Split(msg), "state", 8)

    def test_panel_no_motion(self):
        with patch("socket.create_connection", side_effect=AssertionError):
            for cmd in panel.MOTION:
                self.assertIn(f"<Command>{cmd}</Command>", panel.preview(cmd))

    def test_panel_roundtrip(self):
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen()
            server.settimeout(3)
            connect = socket.create_connection
            events = queue.Queue()
            with patch("socket.create_connection", lambda *_a, **_kw: connect(server.getsockname(), 3)):
                thread = threading.Thread(target=panel.worker,
                    args=("127.0.0.1", "battery", False, threading.Event(), events), daemon=True)
                thread.start()
                with server.accept()[0] as client:
                    client.settimeout(3)
                    _, n, seq = x30.HEADER.unpack(x30.exact(client, 16))
                    self.assertEqual(ET.fromstring(x30.exact(client, n)).findtext("Type"), "2001")
                    client.sendall(x30.frame(2001, 1, "<Items><BatteryLevel>92</BatteryLevel></Items>", seq))
                thread.join(4)
            self.assertEqual(events.get_nowait()[1]["items"]["BatteryLevel"], "92")
            self.assertEqual(events.get_nowait()[0], "done")

    def test_udp(self):
        def data(code, p):
            return x30.decode(struct.pack("<III", code, len(p), 1)+p)[1]
        for length in (72, 88):
            self.assertEqual(data(0x1008, bytes(length-4)+struct.pack("<I", 9))["errors"], 9)
        values = bytearray(60)
        values[0] = 4
        struct.pack_into("<f", values, 24, .125)
        self.assertEqual(data(0x1009, values)["vx_vy_wz"][0], .125)
        self.assertEqual(data(0x1009, values)["state"], 4)
        self.assertEqual(data(0x100A, struct.pack("<i45f", 7, *range(45)))["torque_Nm"][-1], 44)
        self.assertEqual(data(0x100B, bytes(68))["cpu_C"], 0)
        self.assertEqual(data(0x21050F0A, bytes(19)+b"B"+bytes(20))["battery_pct"], 66)
        self.assertIn("unparsed_bytes", data(0x1009, bytes(61)))
        with self.assertRaises(ValueError):
            x30.decode(struct.pack("<III", 0x1009, 60, 1)+bytes(57))

    def test_ros_messages(self):
        header = struct.pack("<III", 1, 5, 3) + ros_read.pack(b"body")
        imu = ros_read.parse("sensor_msgs/Imu", header+struct.pack("<37d", *range(37)))
        self.assertEqual(imu["acc_m_s2"], (25., 26., 27.))
        self.assertEqual(imu["stamp_ns"], 5000000003)
        odom = ros_read.parse("nav_msgs/Odometry", header+ros_read.pack(b"foot")+bytes(85*8))
        self.assertEqual(odom["child_frame"], "foot")
        joint = ros_read.parse("sensor_msgs/JointState", header+struct.pack("<I", 1)+
                  ros_read.pack(b"knee")+struct.pack("<IdII", 1, 0.2, 0, 0))
        self.assertEqual(joint["position"], (.2,))

    def test_pointcloud(self):
        header = bytes(12) + ros_read.pack(b"lidar")
        desc = struct.pack("<III", 1, 2, 3)
        for i, name in enumerate((b"x", b"y", b"z")):
            desc += ros_read.pack(name) + struct.pack("<IBI", 4*i, 7, 1)
        raw = struct.pack(">3f4x3f8x", 1, 2, 3, float("nan"), 7, 8)
        payload = header + desc + struct.pack("<BII", 1, 16, 36) + ros_read.pack(raw) + bytes(1)
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)/"sample.pcd"
            obj = ros_read.parse("sensor_msgs/PointCloud2", payload, target)
            self.assertEqual(obj["points_saved"], 1)
            self.assertEqual(target.read_bytes()[-12:], struct.pack("<3f", 1, 2, 3))

    def test_ros_handshake(self):
        ip, topic, kind = "127.0.0.1", "/battery/level", "std_msgs/UInt8"
        with SimpleXMLRPCServer((ip, 0), logRequests=False) as master, socket.socket() as pub:
            pub.bind((ip, 0))
            pub.listen()
            pub.settimeout(3)
            uri = f"http://{ip}:{master.server_address[1]}/"
            master.register_function(lambda *_: [1,"",[[topic,kind]]], "getPublishedTopics")
            master.register_function(lambda *_: [1,"",[[[topic,["/sensor"]]],[],[]]], "getSystemState")
            master.register_function(lambda *_: [1,"",uri], "lookupNode")
            master.register_function(lambda *_: [1,"",["TCPROS",ip,pub.getsockname()[1]]], "requestTopic")
            def send():
                with pub.accept()[0] as s:
                    s.settimeout(3)
                    size, = struct.unpack("<I", x30.exact(s, 4))
                    x30.exact(s, size)
                    s.sendall(ros_read.pack(ros_read.pack(b"type=std_msgs/UInt8"))+ros_read.pack(b"Z"))
            threading.Thread(target=master.serve_forever, daemon=True).start()
            threading.Thread(target=send, daemon=True).start()
            original = ros_read.call
            try:
                with patch("ros_read.call", lambda url,*a:original(uri,*a)):
                    result = list(ros_read.read_ros(ip, topic, 1))
                    self.assertEqual(result[0]["data"]["value"], 90)
            finally:
                master.shutdown()


if __name__ == "__main__":
    unittest.main()
