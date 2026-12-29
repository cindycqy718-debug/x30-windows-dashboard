"""Offline regression cases, including the six fields from a real gas_client reply."""
import json
import socket
import unittest
from unittest.mock import patch

import dashboard
import ms600_udp as feed


def rows():
    return [dict(name=name,value=value,unit=unit,alarmStatus="0",
                 magnification="10 times amplify" if name in ("O2","NOX") else "No amplify")
            for (name,unit),value in zip(feed.GASES.items(),["0.0","0.0","2.1","0.0","510.0","0.0"])]


def frame(values):
    payload=json.dumps(values).encode()
    return feed.HEADER+len(payload).to_bytes(2,"big")+payload


class NativeGasTests(unittest.TestCase):
    def test_partial_frames_are_keyed_and_do_not_reuse_values(self):
        h=dashboard.Console(read_only=True)
        h.usb={"src":feed.SOURCE}
        h.accept_native_gas(0,feed.decode(frame(rows())))
        r=rows()[::-1][:2]
        r[0]["alarmStatus"]="1"
        h.accept_native_gas(0,feed.decode(frame(r),allow_partial=True))
        s=h.gas_status(h.gas[0])
        self.assertEqual([c['name'] for c in s['channels']],['CO2','NOX'])
        self.assertEqual(s["recent_alarm"],['NOX'])
        self.assertIn('部分',s['issue'])
        self.assertFalse(h.gas_status(h.gas[0]+6)["online"])
        h.accept_native_gas(0,feed.decode(frame(rows())))
        self.assertEqual(len(h.gas_status(h.gas[0])['channels']),6)
        self.assertFalse(h.gas_issue)
        for bad in ([],r+r,rows()+r):
            with self.assertRaises(ValueError):
                feed.decode(frame(bad),allow_partial=True)

    def test_readonly_monitor_has_no_motion(self):
        h=dashboard.Console(read_only=True)
        with patch.object(h.manual,"command") as manual, patch.object(h.motion,"command") as motion:
            for name in ('arm','stand','step','force','move','zero','stop','estop','channel'):
                self.assertFalse(h.command(dict(action=name,confirmed=True))['ok'])
            self.assertEqual(h.control_status()['allowed'],[])
            manual.assert_not_called()
            motion.assert_not_called()

    def test_snapshot(self):
        values=feed.decode(frame(rows()[::-1]))
        self.assertEqual([v["name"] for v in values],list(feed.GASES))
        self.assertEqual([v["value"] for v in values],[0.,0.,21.,0.,510.,0.])
        self.assertEqual(values[2]["raw_value"],"2.1")
        self.assertTrue(values[2]["approximate"])
        self.assertTrue(values[5]["approximate"])
        self.assertFalse(values[4]["approximate"])

    def test_reject_invalid(self):
        data=frame(rows())
        for broken in (data[:-1],data+b'\n',b'x'+data[1:],frame(rows()[:5]),frame(rows()[:1]*6)):
            with self.assertRaises(ValueError):
                feed.decode(broken)
        for key in ("unit","name","magnification","alarmStatus"):
            values=rows()
            values[0][key]="?"
            with self.assertRaises(ValueError):
                feed.decode(frame(values))

    def test_faults_and_outliers(self):
        for k,v in (("alarmStatus","4"),("alarmStatus","6"),("value","NaN"),("value","20.9")):
            values=rows()
            values[2][k]=v
            self.assertIsNone(feed.decode(frame(values))[2]["value"])
        values=rows()
        values[4]["alarmStatus"]="2"
        self.assertEqual(feed.decode(frame(values))[4]["alarm"],2)

    def test_source_and_guard(self):
        h=dashboard.Console()
        entries=feed.decode(frame(rows()))
        self.assertFalse(h.accept_native_gas(0,entries))
        h.usb={"src":feed.SOURCE}
        self.assertFalse(h.accept_native_gas(1,entries))
        self.assertTrue(h.accept_native_gas(0,entries))
        self.assertTrue(h.accept_native_gas(0,entries))
        self.assertEqual(h.gas_status(h.gas[0])["seq"],2)
        self.assertEqual(h.gas_status(h.gas[0]+6)["channels"],[])
        with self.assertRaises(ValueError):
            feed.open_feed("127.0.0.1")

    def test_burst_is_read_without_motion(self):
        h=dashboard.Console()
        h.usb={"src":feed.SOURCE}
        def incoming():
            yield frame(rows())
            yield b"bad"
            h.exit.set()
            raise socket.timeout()
        with patch.object(feed,"open_feed") as open_feed, patch.object(h,"command") as cmd:
            sock=open_feed.return_value.__enter__.return_value
            sock.recv.side_effect=incoming()
            h.gas_loop()
            sock.send.assert_called_once_with(b'{"command":"get_gas"}')
            cmd.assert_not_called()
        self.assertEqual(h.gas[1]["seq"],1)
        self.assertTrue(h.gas_issue)
