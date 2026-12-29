"""Offline contracts for telemetry.overview. No transport or console imports."""
import json
import unittest

from telemetry import overview


# Keep the expected order independent of the mapping being tested.
JOINTS = (
    "fl_hipx", "fl_hipy", "fl_knee", "fr_hipx", "fr_hipy", "fr_knee",
    "hl_hipx", "hl_hipy", "hl_knee", "hr_hipx", "hr_hipy", "hr_knee",
)
TCP_FIELDS = (
    "LeftFrontSway", "LeftFrontHip", "LeftFrontKnee",
    "RightFrontSway", "RightFrontHip", "RightFrontKnee",
    "LeftBackSway", "LeftBackHip", "LeftBackKnee",
    "RightBackSway", "RightBackHip", "RightBackKnee",
)


def topic(path, **data):
    return {"topic": path, "online": True, "data": data}


def tcp_samples():
    state = dict(MotionState="4", ControlMode="1", Speed="-0.32", Electricity="42",
                 CurOdom="0.01076", SumOdom="26.2893", CurRuntime="14718",
                 SumRuntime="1921361", Location="0")
    battery = dict(BatteryLevel="41", Voltage="81.5", BatteryTemperature="26.5", Cycles="17")
    # XML field order is not guaranteed.
    motors = dict(reversed([(key, str(30+i)) for i, key in enumerate(TCP_FIELDS)]))
    return {key: {"items": value} for key, value in
            (("state", state), ("battery", battery), ("motors", motors))}


class OverviewTests(unittest.TestCase):
    def assert_missing(self, result, *fields):
        for key in fields:
            self.assertIsNone(result[key], key)
            self.assertNotIn(key, result["sources"])

    def test_empty_and_map_only_tcp_replies_do_not_confirm_body(self):
        # Map metadata can persist even when every body reading is zero.
        for res, x0, y0, height in (("0", "0", "0", "0"), ("0.1", "-18.9", "-19.9", "281")):
            with self.subTest(res=res):
                nav = tcp_samples()
                for entry in nav.values():
                    entry["items"] = dict.fromkeys(entry["items"], "0")
                nav["state"]["items"].update(Res=res, X0=x0, Y0=y0, H=height)
                result = overview(nav, {})
                self.assertEqual(set(result["invalid"]), {"state", "battery", "motors"})
                self.assert_missing(result, "battery", "voltage", "cycles", "battery_temp",
                                    "pose", "mode", "forward", "runtime", "mileage",
                                    "mileage_total", "max_temp", "hottest")
                self.assertEqual(result["motors"], {})
                self.assertEqual(result["sources"], {})

    def test_map_metadata_and_invalid_body_do_not_mask_live_ros(self):
        nav = tcp_samples()
        for entry in nav.values():
            entry["items"] = dict.fromkeys(entry["items"], "0")
        nav["state"]["items"].update(Res="0.1", X0="-18.9", Y0="-19.9", H="281")
        ros = {"battery": topic("/battery/level", value=42),
               "state": topic("/robot_basic_state", value=0),
               "odom": topic("/leg_odom", child_frame="base_link", linear=(0, 0, 0)),
               "motor_temp": topic("/motor_temperature", value=tuple(range(20, 32)))}
        result = overview(nav, ros)
        self.assertEqual(set(result["invalid"]), {"state", "battery", "motors"})
        self.assertEqual(result["battery"], 42)
        self.assertEqual(result["pose"], 0)
        self.assertEqual(result["forward"], 0)
        self.assertEqual(result["max_temp"], 31)
        self.assert_missing(result, "runtime", "mileage", "mode", "voltage")

    def test_legitimate_tcp_zero_readings(self):
        nav = tcp_samples()
        nav["state"]["items"].update(MotionState="0", ControlMode="0", Speed="0", Electricity="0")
        nav["battery"]["items"].update(BatteryLevel="0", Cycles="0")
        result = overview(nav, {})
        self.assertEqual(result["invalid"], {})
        for key in ("pose", "mode", "forward", "battery", "cycles"):
            self.assertEqual(result[key], 0, key)
        self.assertEqual(result["sources"]["forward"], "TCP 1002")
        self.assertEqual(result["sources"]["battery"], "TCP 2001")

    def test_ros_zero_wins_over_nonzero_lower_priority_readings(self):
        ros = {
            "battery": topic("/battery/level", value=0),
            "battery_state": topic("/battery_state", level=57, voltage=80, cycles=0,
                                   temperatures=(21.5, 25.75, 20)),
            "state": topic("/robot_basic_state", value=0),
            "mode": topic("/control_mode", value=0),
            "odom": topic("/leg_odom", child_frame="base_link", linear=(0, 0.8, 0.1)),
        }
        result = overview(tcp_samples(), ros)
        for key in ("pose", "mode", "forward", "battery", "cycles"):
            self.assertEqual(result[key], 0, key)
        self.assertEqual(result["sources"]["battery"], "/battery/level")
        self.assertEqual(result["sources"]["forward"], "/leg_odom · base_link")
        self.assertEqual(result["battery_temp"], 25.75)
        self.assertEqual(result["voltage"], 80)

    def test_battery_fallback_is_per_field(self):
        nav = tcp_samples()
        ros = {"battery": topic("/battery/level", value=101),
               "battery_state": topic("/battery_state", level=60, voltage=0, cycles=-1,
                                      temperatures=())}
        result = overview(nav, ros)
        self.assertEqual(result["battery"], 60)
        self.assertEqual(result["sources"]["battery"], "/battery_state")
        for key, value in (("voltage", 81.5), ("cycles", 17), ("battery_temp", 26.5)):
            self.assertEqual(result[key], value)
            self.assertEqual(result["sources"][key], "TCP 2001")
        ros["battery_state"]["online"] = False
        self.assertEqual(overview(nav, ros)["battery"], 41)
        nav["battery"]["items"]["Voltage"] = "0"
        result = overview(nav, ros)
        self.assertEqual(result["battery"], 42)
        self.assertEqual(result["sources"]["battery"], "TCP 1002")
        self.assert_missing(result, "voltage", "cycles", "battery_temp")

    def test_disconnect_rejects_cached_samples_and_does_not_carry_over(self):
        ros = {"battery": topic("/battery/level", value=74),
               "motor_temp": topic("/motor_temperature", value=[40.5]*12),
               "odom": topic("/leg_odom", child_frame="base_link", linear=(-0.06, 0, 0))}
        active = overview({}, ros)
        self.assertEqual(active["forward"], -0.06)
        self.assertEqual(active["battery"], 74)
        self.assertEqual(active["max_temp"], 40.5)
        for sample in ros.values():
            sample["online"] = False
        lost = overview({}, ros)
        self.assertEqual(lost, overview({}, {}))
        self.assertEqual(lost["sources"], {})
        self.assertEqual(lost["motors"], {})
        self.assert_missing(lost, "battery", "forward", "max_temp", "hottest", "location")

    def test_forward_requires_known_body_frame(self):
        for frame in ("map", "odom", "", None):
            with self.subTest(frame=frame):
                ros = {"odom": topic("/leg_odom", child_frame=frame, linear=(2, 0, 0)),
                       "velocity": topic("/robot_velocity", linear=(3, 0, 0)),
                       "handle": topic("/handle_state", linear=(1, 0, 0))}
                self.assert_missing(overview({}, ros), "forward")
                result = overview(tcp_samples(), ros)
                self.assertEqual(result["forward"], -0.32)
                self.assertEqual(result["sources"]["forward"], "TCP 1002")

    def test_motor_topic_order_independent_of_joint_state_names(self):
        values = (0, 21, 22, 23, 24, 25, 26, 53.5, 28, 29, 30, 31)
        ros = {"motor_temp": topic("/motor_temperature", value=values),
               "driver_temp": topic("/driver_temperature", value=[99]*12),
               "joints": topic("/joint_states", name=list(reversed(JOINTS)))}
        result = overview(tcp_samples(), ros)
        self.assertEqual(result["motors"], dict(zip(JOINTS, values)))
        self.assertEqual(result["hottest"], "hl_hipy")
        self.assertEqual(result["max_temp"], 53.5)
        self.assertEqual(result["sources"]["motors"], "/motor_temperature")

    def test_bad_motor_arrays_use_named_tcp_values_or_stay_unavailable(self):
        for array in ([0]*12, [38]*11, [33]*13, [23]*11+[float("nan")], None):
            with self.subTest(array=array):
                ros = {"motor_temp": topic("/motor_temperature", value=array)}
                result = overview(tcp_samples(), ros)
                self.assertEqual(result["motors"], dict(zip(JOINTS, range(30, 42))))
                self.assertEqual(result["sources"]["motors"], "TCP 1008")
                self.assertEqual(result["hottest"], "hr_knee")
                self.assertEqual(result["max_temp"], 41)
                nav = tcp_samples()
                del nav["motors"]["items"]["LeftBackSway"]
                result = overview(nav, ros)
                self.assertIn("motors", result["invalid"])
                self.assertEqual(result["motors"], {})
                self.assertNotIn("motors", result["sources"])
                self.assert_missing(result, "hottest", "max_temp")

    def test_cm_to_km_only_for_ros_mileage(self):
        nav = tcp_samples()
        ros = {"mileage": topic("/mileage/current_mileage", value=12345),
               "mileage_total": topic("/mileage/total_mileage", value=200000),
               "run_time": topic("/run_time/current_run_time", value=203)}
        active = overview(nav, ros)
        self.assertAlmostEqual(active["mileage"], 0.12345)
        self.assertEqual(active["mileage_total"], 2)
        self.assertEqual(active["runtime"], 203)
        fallback = overview(nav, {})
        self.assertAlmostEqual(fallback["mileage"], 0.01076)
        self.assertAlmostEqual(fallback["mileage_total"], 26.2893)
        self.assertEqual(fallback["runtime"], 14718)

    def test_partial_and_nonfinite_readings_never_leak_into_json(self):
        for invalid in (True, "nan", "Infinity", None):
            with self.subTest(invalid=invalid):
                nav = tcp_samples()
                nav["state"]["items"].update(Speed=invalid, Location=invalid)
                ros = {"battery": topic("/battery/level", value=invalid),
                       "odom": topic("/leg_odom", child_frame="base_link", linear=(invalid, 0, 0))}
                result = overview(nav, ros)
                self.assertIn("state", result["invalid"])
                self.assert_missing(result, "forward", "location", "pose", "mode")
                self.assertEqual(result["battery"], 41)
                json.dumps(result, allow_nan=False)


if __name__ == "__main__":
    unittest.main()
