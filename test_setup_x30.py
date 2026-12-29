"""Portable first-run settings, read-only routing and dashboard startup tests."""
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import check_wlan
import dashboard
import guide_log
import read_x30
import setup_x30
import x30_settings as settings


class PortableTests(unittest.TestCase):
    data = dict(adapter="Wi-Fi 4", ssid="LAB-X30-TEST", pc_ip="192.168.1.125")

    def test_config_wizard(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / "x30.local.json"
            self.assertFalse(settings.load(path)[1])
            path.write_text("{", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Setup-X30"):
                settings.load(path)
            with patch.object(setup_x30, "ROOT", root), patch("subprocess.run") as ps, \
                    patch("builtins.input", side_effect=list(self.data.values())), patch("sys.stdout", io.StringIO()):
                # Run the actual validator while changing only the output directory.
                (root / "x30_settings.py").write_bytes(Path(settings.__file__).read_bytes())
                setup_x30.configure()
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), self.data)
            self.assertEqual(settings.load(path), tuple(self.data.values()))
            self.assertEqual(ps.call_count, 1)
            self.assertIn("Get-NetAdapter", ps.call_args.args[0][-1])

    def test_reject_unsafe_or_placeholder_settings(self):
        for change in (dict(ssid=""), dict(ssid="X30_EXAMPLE_5G"), dict(ssid="气"*11),
                       dict(adapter="WLAN *"), dict(adapter="abc\n"), dict(extra="x"),
                       *(dict(pc_ip="192.168.1."+n) for n in ("0","1","103","105","106","255")),
                       dict(pc_ip="192.168.2.123"), dict(pc_ip=123)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                settings.validate(dict(self.data, **change))

    def test_no_config_no_network(self):
        with patch("check_wlan.SSID", ""), patch("check_wlan.powershell") as ps, \
                patch("socket.create_connection") as tcp, self.assertRaisesRegex(ValueError, "Setup-X30"):
            read_x30.read_status()
        ps.assert_not_called()
        tcp.assert_not_called()

    def test_ssid_not_interpolated_into_powershell(self):
        with patch("check_wlan.SSID", "Lab'$(Test-Example)"), patch("check_wlan.ADAPTER", "Wi-Fi 4"), \
                patch("check_wlan.powershell") as ps:
            check_wlan.route()
        script = ps.call_args.args[0]
        for key in ("Lab'", "Test-Example", "Wi-Fi 4", "@@N@@", "@@S@@"):
            self.assertNotIn(key, script)
        self.assertIn("InterfaceGuid", script)

    def test_alternate_adapter_source_and_only_one_status_read(self):
        ip = self.data["pc_ip"]
        link = dict(wifi_alias="Wi-Fi 4", nic="Wi-Fi 4", src=ip, wlan=[ip+"/24"],
                    dest="192.168.1.0/24", hop="0.0.0.0", gateway=None, idx=7, target_ssid=True)
        with patch.object(guide_log, "ADAPTER", "Wi-Fi 4"), patch.object(guide_log, "PC_IP", ip), \
                patch.object(read_x30, "PC_IP", ip), patch("check_wlan.route", return_value=link), \
                patch("socket.create_connection") as tcp, patch("sys.stdout", io.StringIO()), \
                patch("x30.reply", return_value={"items":{"Electricity":"60","MotionState":"0"}}):
            read_x30.read_status()
            tcp.assert_called_once_with(("192.168.1.106", 30000), timeout=8, source_address=(ip, 0))
            sock = tcp.return_value.__enter__.return_value
            sock.sendall.assert_called_once()
            self.assertIn(b"<Type>1002</Type>", sock.sendall.call_args.args[0])
            link["target_ssid"] = False
            with self.assertRaises(ValueError):
                read_x30.read_status()
            self.assertEqual(tcp.call_count, 1)

    def test_default_dashboard_is_monitor(self):
        with patch("sys.argv", ["dashboard.py", "--no-browser"]), patch.object(dashboard, "Server"), \
                patch.object(dashboard, "Console") as console, patch("sys.stdout", io.StringIO()):
            console.return_value.last_view = -100
            dashboard.main()
        self.assertTrue(console.call_args.kwargs["read_only"])
        self.assertFalse(console.call_args.kwargs["tcp_posture"])
        self.assertFalse(console.call_args.kwargs["gamepad"])

    def test_public_windows_launch_modes(self):
        root = Path(dashboard.__file__).parent
        for alias in ("X30-Posture.cmd", "X30-Gamepad.cmd"):
            self.assertIn('call "%~dp0X30-Dashboard.cmd"', (root/alias).read_text(encoding="utf-8"))
        for launcher, flag, expected in (
                ("X30-Dashboard.cmd", "--dashboard", (False, False, True)),
                ("X30-Posture-Only.cmd", "--tcp-posture", (False, True, False)),
                ("X30-Monitor.cmd", "--read-only", (True, False, False))):
            with self.subTest(launcher=launcher), patch("sys.argv", ["dashboard.py", flag, "--no-browser"]), \
                    patch.object(dashboard, "Server"), patch.object(dashboard, "Console") as console, \
                    patch("sys.stdout", io.StringIO()):
                script = (root/launcher).read_text(encoding="utf-8")
                self.assertIn("dashboard.py " + flag, script)
                self.assertIn("x30.local.json", script)
                console.return_value.last_view = -100
                dashboard.main()
                mode = console.call_args.kwargs
                self.assertEqual((mode["read_only"], mode["tcp_posture"], mode["gamepad"]), expected)
                self.assertEqual(mode["posture_only"], mode["tcp_posture"])

    def test_history_resolves_configured_client_ip(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(dashboard,"PC_IP","192.168.1.125"):
            root = Path(folder)
            report = dict(time="2025-01-01 00:00:00", by_request=[[
                "[2025-01-01 00:00:01] Received stand up or sit down command 0x21010202"]],
                link_events=["[2025-01-01 00:00:02] clean unactivated ip 0x7d01a8c0"])
            (root/"X30-motion-report-20250101-000000.json").write_text(json.dumps(report),encoding="utf-8")
            self.assertEqual(dashboard.controller_history(root)["client_cleanup"],"2025-01-01 00:00:02")
