"""Offline only. Isolated loopback console on an OS-assigned port, no robot workers."""
import io
import json
import threading
import unittest
from contextlib import redirect_stdout
from unittest.mock import MagicMock, patch, call

import dashboard
import ms600_link as link
from ms600_relay import _packet
from ms600_reader import poll6, unpack_round
from ms600_rtu import request
from test_ms600_rtu import sample

NAMES = (b"CO", b"H2S", b"O2", b"EX", b"CO2", b"NOX")
FRAMES = [sample(name=name, alarm=i if i<=2 else 0) for i, name in enumerate(NAMES)]
PACKET = _packet(1,1,FRAMES)


class GasLinkTests(unittest.TestCase):
    def test_serial_requests_in_order(self):
        dev, cancel = MagicMock(), MagicMock()
        cancel.wait.return_value = False
        dev.in_waiting = 0
        dev.write.side_effect = len
        dev.read.side_effect = io.BytesIO(b"".join(FRAMES)).read
        self.assertEqual(poll6(dev,1,9600,cancel), FRAMES)
        self.assertEqual(dev.write.call_args_list,[call(request(1,i)) for i in range(1,7)])

    def test_abort_on_input_cancel_and_timeout(self):
        dev, cancel = MagicMock(), MagicMock()
        cancel.wait.return_value = True
        with self.assertRaises(InterruptedError):
            poll6(dev,1,9600,cancel)
        dev.in_waiting = 1
        cancel.wait.return_value = False
        with self.assertRaises(ValueError):
            poll6(dev,1,9600,cancel)
        dev.write.assert_not_called()
        dev.in_waiting = 0
        dev.write.side_effect = len
        dev.read.return_value = b""
        with self.assertRaises(ValueError):
            poll6(dev,1,9600,cancel)
        dev.write.assert_called_once_with(request(1,1))

    def test_bad_packet(self):
        for bad in [PACKET[1:], PACKET+b"x", b"x"+PACKET[1:], _packet(1,1,[FRAMES[1]]*6),
                    _packet(1,0,FRAMES), PACKET[:-1]+bytes([PACKET[-1]^1])]:
            with self.assertRaises(ValueError):
                unpack_round(bad)

    def test_invalid_does_not_refresh_age(self):
        h = dashboard.Console()
        obj = dict(source="SSH .106", packet=PACKET.hex())
        self.assertFalse(h.receive_gas(obj)["ok"])
        h.usb = {"idx": 1}
        self.assertTrue(h.receive_gas(obj)["ok"])
        t = h.gas[0]
        self.assertFalse(h.receive_gas(obj)["ok"])
        new = dict(source="UDP .106",packet=_packet(1,2,FRAMES).hex())
        self.assertFalse(h.receive_gas(new)["ok"])
        with self.assertRaises(ValueError):
            h.receive_gas(dict(obj,packet="00"))
        self.assertTrue(h.gas_status(t+5.9)["online"])
        self.assertFalse(h.gas_status(t+6)["online"])
        self.assertEqual(h.gas_status(t+6)["channels"],[])
        self.assertEqual(t, h.gas[0])

    def test_end_to_end_separate_loopback(self):
        with dashboard.Server((dashboard.HOST,0),dashboard.Handler) as srv:
            srv.hub = dashboard.Console()
            port = srv.server_port
            self.assertNotEqual(port,8765)
            origin = f"http://127.0.0.1:{port}"
            worker = threading.Thread(target=srv.serve_forever, daemon=True)
            worker.start()
            try:
                with patch.object(dashboard,"PORT",port), patch.object(link,"PORT",port), \
                     patch.object(dashboard,"ORIGIN",origin),patch.object(link,"ORIGIN",origin), \
                     redirect_stdout(io.StringIO()),patch.object(srv.hub,"command") as cmd:
                    feed = link.Feed(False)
                    feed.deliver(PACKET,"本机串口")
                    data = json.loads(feed._call("/api/status"))["gas"]
                    self.assertTrue(data["online"])
                    self.assertEqual([x["name"].encode() for x in data["channels"]],list(NAMES))
                    self.assertEqual(data["channels"][2]["alarm"],2)
                    self.assertFalse(feed.deliver(PACKET,"本机串口"))
                    feed.last_ok -= 7
                    with self.assertRaisesRegex(ValueError,"回退"):
                        feed.deliver(PACKET,"本机串口")
                    with self.assertRaises(ValueError):
                        link.Feed(False)
                    feed.token = "wrong"
                    with self.assertRaises(ValueError):
                        feed.deliver(_packet(1,2,FRAMES),"本机串口")
                    cmd.assert_not_called()
            finally:
                srv.shutdown()
                worker.join()


if __name__=="__main__":
    unittest.main()
