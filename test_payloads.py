"""Offline ROS publisher fixtures. Real network access is forbidden."""
import io
import math
import struct
import unittest
from x30_settings import PC_IP
from unittest.mock import MagicMock, patch
import xmlrpc.client as rpc

import payloads as p


def packet(kind, raw):
    return p.pack(p.pack(("type="+kind).encode())) + p.pack(raw)


class PayloadTests(unittest.TestCase):
    def setUp(self):
        self.http = self.enterContext(patch.object(p.http.client, "HTTPConnection"))
        self.tcp = self.enterContext(patch.object(p.socket, "create_connection"))
        self.http.side_effect = AssertionError("unexpected HTTP")
        self.tcp.side_effect = AssertionError("unexpected TCP")

    def test_catalog_pins_each_master_and_only_queries_two_methods(self):
        names = ["/co2", "/motor_temperature", "/humidity"]
        def connect(host, port, *, timeout, source_address):
            self.assertEqual(port, 11311)
            self.assertEqual(source_address, (PC_IP, 0))
            self.assertGreater(timeout, 0)
            if host == p.HOSTS[1]:
                raise TimeoutError("no response")
            self.assertEqual(host, p.HOSTS[0])
            conn = MagicMock()
            def reply():
                args, method = rpc.loads(conn.request.call_args.args[2])
                self.assertEqual(args[0], p.CALLER)
                values = {"getPublishedTopics": [[s, "std_msgs/Float32"] for s in names],
                          "getSystemState": [[[s, ["/receiver"]] for s in names], [], []]}
                result = MagicMock(status=200)
                result.read.return_value = rpc.dumps(([1, "", values[method]],), methodresponse=True).encode()
                return result
            conn.getresponse.side_effect = reply
            return conn
        self.http.side_effect = connect
        result = p.catalog()
        self.assertIsInstance(result["pc_ms"], int)
        a, b = result["hosts"]
        self.assertEqual(a["error"], "")
        self.assertEqual({r["name"] for r in a["topics"] if r["environment"]}, {"/co2", "/humidity"})
        self.assertTrue(b["error"])
        self.assertEqual(b["topics"], [])
        self.tcp.assert_not_called()

    def test_internal_heat_and_commands_are_not_environment(self):
        for name in ("/battery/temperature", "/motor_temperature", "/driver_temperature",
                     "/motion_cpu/temperature", "/imu/temp", "/lidar/temperature",
                     "/gas/alarm", "/gas_sensor/cmd", "/joint_states"):
            with self.subTest(name=name):
                self.assertFalse(p._candidate(name, "std_msgs/Float32", ["/receiver"]))
        self.assertFalse(p._candidate("/temperature", "sensor_msgs/Temperature", ["/cpu_monitor"]))
        for name in ("/sensor/TVOC", "/gas/CO2", "/environment/humidity", "/barometer",
                     "/weather/air_pressure", "/环境/温湿度"):
            self.assertTrue(p._candidate(name, "vendor/Reading", []), name)
        self.assertTrue(p._candidate("/reading", "std_msgs/Float32", ["/gas_driver"]))

    def test_standard_ros_payloads(self):
        head = struct.pack("<III", 8, 12, 3000) + p.pack(b"sensor")
        for suffix, reading, expected, unit in (("Temperature", -3.5, -3.5, "°C"),
                ("RelativeHumidity", .625, 62.5, "%"), ("FluidPressure", 101200, 101200, "Pa")):
            result = p._decode("sensor_msgs/"+suffix, head+struct.pack("<dd", reading, .01))
            self.assertEqual((result["value"], result["unit"]), (expected, unit))
        for value in (-.1, 1.1, math.nan):
            with self.assertRaises(ValueError):
                p._decode("sensor_msgs/RelativeHumidity", head+struct.pack("<dd", value, 0))
        with self.assertRaises(ValueError):
            p._decode("sensor_msgs/Temperature", head)

    def test_untrusted_addresses_rejected(self):
        for args in [("192.168.1.103", "/gas"), (p.HOSTS[0], "/gas", "127.0.0.1")]:
            with self.assertRaises(ValueError):
                p.sample(*args)
        for peer, port in [("ysc.example", 40001), (p.HOSTS[1], 40001), ("localhost", 40001),
                           ("ysc", 30000), ("ysc", -1), ("ysc", 65536)]:
            with self.assertRaises(ValueError):
                p._publisher_port(p.HOSTS[0], peer, port)

    def test_single_read_pins_alias_and_preserves_zero(self):
        wire = io.BytesIO(packet("std_msgs/Float32", struct.pack("<f", 0.0)) + b"unread")
        self.tcp.side_effect = None
        sock = self.tcp.return_value.__enter__.return_value
        sock.recv.side_effect = wire.read
        with patch.object(p, "_call", side_effect=[
                [["/gas/ch4", "std_msgs/Float32"]], [[["/gas/ch4", ["/gas"]]], [], []],
                "http://ysc:41001/", ["TCPROS", "ysc", 41002]]) as calls:
            sample = p.sample(p.HOSTS[1], "/gas/ch4")
        self.assertEqual([c.args[4] for c in calls.call_args_list],
                         ["getPublishedTopics", "getSystemState", "lookupNode", "requestTopic"])
        self.assertEqual(self.tcp.call_args.args[0], (p.HOSTS[1], 41002))
        self.assertEqual(self.tcp.call_args.kwargs["source_address"], (p.SOURCE, 0))
        self.assertEqual(sample["value"], 0)
        self.assertIn("单位未确认", sample["unit"])
        self.assertEqual(wire.read(), b"unread")
        sock.sendall.assert_called_once()

    def test_ambiguous_unknown_or_unsupported_topic_aborts_before_lookup(self):
        for name, kind, pubs in (("/battery/temperature", "sensor_msgs/Temperature", ["/bms"]),
                                 ("/gas", "std_msgs/Float32", ["/one", "/two"]),
                                 ("/gas", "std_msgs/Bool", ["/one"]),
                                 ("/gas", "vendor/Custom", ["/one"]),
                                 ("/gas", "std_msgs/Float32", [])):
            with patch.object(p, "_call", side_effect=[[[name, kind]], [[[name, pubs]], [], []]]):
                with self.assertRaises(ValueError):
                    p.sample(p.HOSTS[0], name)
        self.tcp.assert_not_called()


if __name__ == "__main__":
    unittest.main()
