"""Loopback-only HTTP contract tests. No robot components are started."""
from contextlib import closing
import http.client
import json
import threading
import unittest
from unittest.mock import patch

import dashboard


class LocalConsoleTests(unittest.TestCase):
    def test_gamepad_opens_on_tcp_without_arming(self):
        h=dashboard.Console(gamepad=True)
        status=h.snapshot()["motion"]
        self.assertEqual(status["channel"],"tcp")
        self.assertEqual(status["tx_count"],0)
        self.assertFalse(status["armed"])
        self.assertFalse(h.command(dict(action="estop",channel="tcp"))["ok"])
        self.assertFalse(h.command(dict(action="estop",channel="udp",confirmed=True))["ok"])
        self.assertEqual(h.snapshot()["motion"]["tx_count"],0)

    @classmethod
    def setUpClass(cls):
        cls.httpd = dashboard.Server((dashboard.HOST, 0), dashboard.Handler)
        cls.service = dashboard.Console()
        cls.httpd.hub = cls.service
        cls.worker = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.worker.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.worker.join()
        cls.httpd.server_close()

    def get(self, path, *, headers=None, payload=None):
        hd = {"Host": f"127.0.0.1:{dashboard.PORT}"}
        hd.update(headers or {})
        with closing(http.client.HTTPConnection(*self.httpd.server_address, timeout=3)) as c:
            c.request("GET" if payload is None else "POST", path, payload, hd)
            response = c.getresponse()
            return response.status, response.read()

    def test_posture_console_restricts_channel_and_actions(self):
        hub=dashboard.Console(posture_only=True)
        with patch.object(hub.manual,"command",return_value={"ok":True}) as cmd, patch.object(dashboard,"direct",return_value=True):
            for a in ("arm","channel","move","step","speed","force","zero","stop","heartbeat"):
                self.assertFalse(hub.command(dict(action=a,channel="udp",choice="tcp"))["ok"])
            self.assertFalse(hub.command(dict(action="stand",channel="tcp"))["ok"])
            cmd.assert_not_called()
            self.assertTrue(hub.command(dict(action="stand",channel="udp"))["ok"])
            cmd.assert_called_once()

    def test_health_identifies_service_without_refreshing_last_view(self):
        view_time=self.service.last_view
        with closing(http.client.HTTPConnection(*self.httpd.server_address,timeout=3)) as c:
            c.request("GET","/api/health",headers={"Host":f"127.0.0.1:{dashboard.PORT}"})
            r=c.getresponse()
            self.assertEqual(r.read(),b"x30-console-v1")
            self.assertEqual(r.getheader("X-X30-Mode"),"full")
        self.assertEqual(self.service.last_view,view_time)

    def test_loopback_and_document(self):
        self.assertEqual(self.get("/", headers={"Host": "example.com"})[0], 403)
        self.assertEqual(self.get("/api/status", headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.get("/../motion.py")[0], 404)
        page = self.get("/")[1]
        self.assertIn(self.service.token.encode(), page)
        self.assertNotIn(b"__TOKEN__", page)
        for resource in dashboard.FILES:
            self.assertEqual(self.get("/" + resource)[0], 200)

    def test_second_process_cannot_take_over_active_listener(self):
        with self.assertRaises(OSError):
            with dashboard.Server(self.httpd.server_address, dashboard.Handler):
                self.fail("another dashboard unexpectedly bound the live endpoint")

    def test_empty_real_sources_never_return_mock_samples(self):
        for endpoint in ("frame", "cloud", "history"):
            self.assertEqual(self.get("/api/" + endpoint), (204, b""))
        status, raw = self.get("/api/status")
        self.assertEqual(status, 200)
        data = json.loads(raw)
        self.assertFalse(data["camera"]["online"])
        self.assertIsNone(data["ros"]["joints"]["data"])
        self.assertFalse(data["motion"]["armed"])
        self.assertNotIn("lease", data["motion"])

    def test_no_inadvertent_controls(self):
        hd = {"Origin": dashboard.ORIGIN, "Content-Type":"application/json", "X-X30":self.service.token}
        with patch.object(self.service.motion, "command") as motion:
            for invalid in ({"Origin":"http://example.com"}, {"X-X30":"bad"}, {"Content-Type":"text/plain"}):
                self.assertEqual(self.get("/api/control", headers={**hd, **invalid}, payload='{"action":"arm"}')[0],403)
            for act in ("stop","estop","stream"):
                _,raw = self.get("/api/control", headers=hd, payload=json.dumps({"action":act}))
                self.assertFalse(json.loads(raw)["ok"])
            motion.assert_not_called()

    def test_stream_pauses_independently(self):
        console = dashboard.Console()
        console.usb = {"idx":3}
        console.channel = "tcp"
        with patch.object(console.motion, "command") as motion:
            for key in ("imu", "joints"):
                for value in (False, True):
                    self.assertTrue(console.command(dict(action="stream", key=key, enabled=value))["ok"])
                    self.assertEqual(console.snapshot()["ros"][key]["enabled"], value)
            with self.assertRaises(ValueError):
                console.command(dict(action="stream", key="mode", enabled=False))
            with patch.object(console.motion, "snapshot", return_value={"armed": True}):
                self.assertFalse(console.command(dict(action="lidar",hz=0))["ok"])
            motion.assert_not_called()

    @patch("dashboard.direct", return_value=True)
    def test_channel_selection_never_drives_and_rejects_stale_tabs(self, direct):
        console = dashboard.Console()
        console.usb = {"idx": 3}
        self.assertEqual(console.channel,"udp")
        console.channel = "tcp"
        choose = dict(action="channel", channel="tcp", choice="udp")
        with patch.object(console.motion, "command") as tcp, patch.object(console.manual, "command") as udp:
            self.assertFalse(console.command(dict(action="arm", confirmed=True))["ok"])
            self.assertTrue(console.command(choose)["ok"])
            self.assertEqual(console.snapshot()["motion"]["channel"], "udp")
            self.assertFalse(console.command(dict(action="arm", channel="tcp", confirmed=True))["ok"])
            back = dict(action="channel", channel="udp", choice="tcp")
            for armed, pending in ((True, ""), (False, "stand")):
                with patch.object(console.manual, "snapshot", return_value=dict(armed=armed, pending=pending)):
                    self.assertFalse(console.command(back)["ok"])
            self.assertTrue(console.command(back)["ok"])
            udp.assert_not_called()
            tcp.assert_not_called()

    def test_payload_reader_requires_page_and_dedicated_route(self):
        with patch.object(dashboard.payloads, "catalog") as catalog:
            self.assertEqual(self.get("/api/payloads")[0],403)
            result = self.get("/api/payloads",headers={"X-X30":self.service.token})
            self.assertFalse(json.loads(result[1])["ok"])
            catalog.assert_not_called()
            console = dashboard.Console()
            console.usb = {"idx": 3}
            catalog.return_value = dict(hosts=[],pc_ms=123)
            with patch("dashboard.direct",return_value=True):
                with patch.object(console.manual, "snapshot",return_value={"armed": True}):
                    self.assertFalse(console.inspect_payloads()["ok"])
                    catalog.assert_not_called()
                self.assertTrue(console.inspect_payloads()["ok"])
                catalog.assert_called_once()

    def test_isolated_manual_http_path_during_lidar_event(self):
        # Only the ephemeral test server is reachable. No robot workers or UDP.
        import manual
        from test_manual import readings, FakeWriter, STAND, TOGGLE, NEUTRAL
        ros, writer = readings(), FakeWriter()
        ros["lidar_errors"].update(connected=True,publisher="/livox_lidar_publisher2",
                                   data={"value":0x0BAA0003},last_event={"value":0x0BAA0003})
        clock = 100.
        hd = {"Origin":dashboard.ORIGIN, "Content-Type":"application/json","X-X30":self.service.token}
        def post(action,**kwargs):
            status, raw = self.get("/api/control",headers=hd,
                payload=json.dumps(dict(action=action,channel="udp",**kwargs)))
            self.assertEqual(status,200)
            result = json.loads(raw)
            self.assertTrue(result["ok"],result)
            return result
        with patch("dashboard.direct",return_value=True), patch("manual.monotonic",lambda:clock), \
             patch.object(manual,"socket"),patch.object(self.service,"usb",{"idx":3}), \
             patch.object(self.service.sensors,"snapshot",return_value=ros):
            hub=manual.ManualHub(lambda:ros,writer)
            with patch.object(self.service,"manual",hub),patch.object(hub._thread,"is_alive",return_value=True):
                hub.route(True,3)
                hub.snapshot()
                clock+=.36
                lease=post("arm",confirmed=True,manualConfirmed=True)["lease"]
                self.assertEqual(writer.frames,[])
                post("stand",lease=lease,seq=1)
                ros["state"]["data"]["value"]=3
                post("heartbeat",lease=lease,seq=2)
                for i in range(3,5):
                    clock+=.18
                    post("heartbeat",lease=lease,seq=i)
                post("step",lease=lease,seq=5)
                ros["state"]["data"]["value"]=4
                post("heartbeat",lease=lease,seq=6)
                for i in range(7,9):
                    clock+=.18
                    post("heartbeat",lease=lease,seq=i)
                post("move",lease=lease,seq=9,direction="forward")
                hub._check(clock,transmit=True)
                post("zero",lease=lease,seq=10)
                post("stop",lease=lease,seq=11,confirmed=True)
                self.assertFalse(hub.snapshot()["armed"])
                self.assertEqual(writer.frames,[STAND,TOGGLE,(0x21010130,1092),*NEUTRAL,*NEUTRAL,TOGGLE])
