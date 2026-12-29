"""Local posture protocol tests. No packets leave the test process."""
import time
import unittest
from x30_settings import PC_IP
from unittest.mock import Mock, patch
from xml.etree import ElementTree as ET

import dashboard
import posture
from test_manual import readings
from telemetry import MOTOR_KEYS
import x30


class PostureTests(unittest.TestCase):
    def setUp(self):
        self.hub=dashboard.Console(posture_only=True,tcp_posture=True)
        self.p=self.hub.tcp_pose
        self.now=time.monotonic()
        self.ros=readings()
        self.hub.sensors.snapshot=lambda:self.ros
        self.nav=dict(MotionState=0,ChargeState=0,OnDockState=0,Speed=0,ControlMode=0,
                      MotorState=0,GaitState=0,MapUpdateState=0,Electricity=88,Location=1)
        self.hub.nav={k:(self.now-.04,1,dict(items=v)) for k,v in dict(
            state=self.nav,battery=dict(Voltage=82,ProtectedState=0),
            task=dict(Status=0,ErrorCode=0),motors={k:28 for k in MOTOR_KEYS.values()}).items()}
        self.p.route(8)
        self.p.snapshot()
        self.p.stable-=1
        self.req=dict(action="stand",channel="tcp",confirmed=True,
                      expected_session=0,expected_tx=0,expected_pose=0)
        self.net=Mock()
        self.net.getsockname.return_value=(PC_IP,12345)
        for override in (patch("dashboard.direct",return_value=True),
                         patch("posture.socket.socket",return_value=self.net),
                         patch("posture.threading.Thread"),patch.object(self.p,"_log")):
            override.start()
            self.addCleanup(override.stop)

    def unified(self):
        self.hub.tcp_pose=None
        self.hub.posture_only=False
        self.hub.quick_pose=self.p
        self.hub.gamepad=True
        self.hub.usb=dict(idx=8)
        self.hub.motion.route(True,8)
        return dict(self.req,quick=True,epoch=0)

    def test_unified_quick_pose_is_exclusive_and_preserves_trace(self):
        q=self.unified()
        self.assertIn("stand",self.hub.control_status()["quick"]["allowed"])
        self.assertFalse(self.hub.command(dict(q,epoch=7))["ok"])
        for flag in (dict(armed=True,pending=""),dict(armed=False,pending="step")):
            with patch.object(self.hub.motion,"snapshot",return_value=flag):
                self.assertFalse(self.hub.command(q)["ok"])
        self.net.sendall.assert_not_called()
        self.assertTrue(self.hub.command(q)["ok"])
        m=self.hub.control_status()
        self.assertEqual(m["pending"],"stand")
        self.assertEqual(m["tx_count"],1)
        self.assertEqual(m["quick"]["transition"]["code"],16)
        self.assertNotIn("arm",m["allowed"])
        with patch.object(self.hub.motion,"command") as cmd:
            for action in ("arm","move","channel","stand","lie","step"):
                self.assertFalse(self.hub.command(dict(channel="tcp",action=action,confirmed=True))["ok"])
            cmd.assert_not_called()
        self.net.sendall.assert_called_once()

    def test_keyboard_begin_requires_two_stable_hosts_and_current_page(self):
        self.unified()
        req = dict(channel="tcp", action="begin", confirmed=True, session=0, epoch=0)
        state = dict(armed=False, pose=3, allowed=["arm", "begin"], tx_count=0, pending="")
        with patch.object(self.hub.motion,"snapshot",return_value=state), \
                patch.object(self.hub.motion,"command",return_value=dict(ok=True)) as cmd:
            self.assertTrue(self.hub.control_status()["keyboard"])
            self.assertFalse(self.hub.command(req)["ok"])
            self.ros["state"]["data"]["value"]=self.nav["MotionState"]=3
            self.assertNotIn("begin", self.hub.control_status()["allowed"])
            self.p.stable-=1
            self.assertIn("begin", self.hub.control_status()["allowed"])
            for change in (dict(session=1),dict(epoch=1),dict(confirmed=False)):
                self.assertFalse(self.hub.command({**req,**change})["ok"])
            cmd.assert_not_called()
            self.assertTrue(self.hub.command(req)["ok"])
            self.assertFalse(self.hub.command(req)["ok"])
            cmd.assert_called_once_with(req)

    def test_unified_estop_invalidates_a_connecting_posture(self):
        q=self.unified()
        def interrupt(*args):
            with patch.object(self.hub.motion,"command",return_value=dict(ok=True)) as cmd:
                self.assertTrue(self.hub.command(dict(channel="tcp",action="estop",confirmed=True))["ok"])
                cmd.assert_called_once()
        self.net.connect.side_effect=interrupt
        self.assertFalse(self.hub.command(q)["ok"])
        self.assertFalse(self.hub.command(q)["ok"])
        self.net.sendall.assert_not_called()
        self.assertEqual(self.p.pending,"")

    def test_no_automatic_or_duplicate_send(self):
        self.assertIn("stand",self.p.snapshot()["allowed"])
        self.net.sendall.assert_not_called()
        for change in (dict(action="step"),dict(action="move"),dict(action="lie"),dict(channel="udp"),
                       dict(expected_tx=2),dict(expected_session=2),dict(confirmed=False)):
            self.assertFalse(self.hub.command({**self.req,**change})["ok"])
        self.assertTrue(self.hub.command(self.req)["ok"])
        self.assertFalse(self.hub.command(self.req)["ok"])
        self.net.sendall.assert_called_once()
        xml=ET.fromstring(self.net.sendall.call_args.args[0][16:])
        self.assertEqual((xml.findtext("Type"),xml.findtext("Command")),("2","16"))
        self.p.observe(self.p.start+14.1,None)
        self.assertEqual(self.p.trace["result"],"timeout")
        self.assertFalse(self.hub.command(self.req)["ok"])
        self.net.sendall.assert_called_once()

    def test_charge_dock_and_disagreement(self):
        for key in ("ChargeState","OnDockState","MotorState","MotionState"):
            for v in (1,None):
                self.nav[key]=v
                self.assertFalse(self.hub.command(self.req)["ok"])
            self.nav[key]=0
        self.hub.nav.pop("state")
        self.assertFalse(self.hub.command(self.req)["ok"])
        self.net.sendall.assert_not_called()

    def test_observed_only_when_no_matching_ack(self):
        self.hub.command(self.req)
        self.p.trace["ack"]="unknown"
        self.ros["state"]["data"]["value"]=self.nav["MotionState"]=2
        self.hub.nav["state"]=(self.p.start+.05,1,dict(items=self.nav))
        self.p.observe(self.p.start+.1,None)
        self.p.observe(self.p.start+.6,self.p._settled)
        self.assertEqual(self.p.pending,"stand")
        self.hub.nav["state"]=(self.p.start+3.45,1,dict(items=self.nav))
        self.p.observe(self.p.start+3.5,self.p._settled)
        self.assertEqual(self.p.trace["result"],"observed")

    def test_ack_plus_two_transitions_and_lie_code(self):
        self.hub.command(self.req)
        self.p.trace["ack"]="accepted"
        self.ros["state"]["data"]["value"]=1
        self.p.observe(self.p.start+.1,None)
        self.ros["state"]["data"]["value"]=self.nav["MotionState"]=2
        self.nav["ControlMode"]=self.ros["mode"]["data"]["value"]=1
        self.hub.nav["state"]=(self.p.start+.2,1,dict(items=self.nav))
        self.p.observe(self.p.start+.3,None)
        self.assertEqual(self.p.pending,"stand")
        self.p.observe(self.p.start+.8,self.p._settled)
        self.assertEqual(self.p.pending,"stand")
        self.hub.nav["state"]=(self.p.start+3.65,1,dict(items=self.nav))
        self.p.observe(self.p.start+3.7,self.p._settled)
        self.assertEqual(self.p.trace["result"],"confirmed")
        self.hub.nav["state"]=(time.monotonic(),1,dict(items=self.nav))
        self.p.snapshot()
        self.p.stable-=1
        self.assertTrue(self.hub.command({**self.req,"action":"lie","expected_tx":1,"expected_pose":2})["ok"])
        xml=ET.fromstring(self.net.sendall.call_args.args[0][16:])
        self.assertEqual(xml.findtext("Command"),"15")

    def test_431_lie_records_transient_stepping_without_sending_again(self):
        self.ros["state"]["data"]["value"]=self.nav["MotionState"]=3
        self.p.snapshot()
        self.p.stable-=1
        self.assertTrue(self.hub.command({**self.req,"action":"lie","expected_pose":3})["ok"])
        settled=None
        for delta,pose in [(.54,4),(1.75,3),(2.12,5),(3.14,0),(4.0,0),(10.01,0)]:
            self.ros["state"]["data"]["value"]=self.nav["MotionState"]=pose
            self.hub.nav["state"]=(self.p.start+delta-.04,1,dict(items=self.nav))
            self.p.observe(self.p.start+delta,settled)
            settled=self.p._settled
            if delta<10:
                self.assertEqual(self.p.pending,"lie")
        self.assertEqual(self.p.trace["result"],"observed")
        self.assertEqual(self.p.trace["ack"],"unknown")
        self.assertEqual(self.p.trace["final_pose"],0)
        self.assertTrue(self.p.trace["stepping_seen"])
        self.assertEqual([r["value"] for r in self.p.trace["states"]],[3,4,3,5,0])
        self.net.sendall.assert_called_once()

    def test_stepping_never_passes_as_lying(self):
        self.ros["state"]["data"]["value"]=self.nav["MotionState"]=3
        self.p.snapshot()
        self.p.stable-=1
        self.hub.command({**self.req,"action":"lie","expected_pose":3})
        self.ros["state"]["data"]["value"]=self.nav["MotionState"]=4
        self.p.observe(self.p.start+14.1,None)
        self.assertEqual(self.p.trace["result"],"timeout")
        self.assertTrue(self.p.trace["stepping_seen"])
        self.assertNotIn("lie",self.p.snapshot()["allowed"])
        self.net.sendall.assert_called_once()

    def test_replies(self):
        for cmd, err, expected in ((16,0,"accepted"),(16,1,"rejected"),(15,0,"unmatched")):
            raw=x30.frame(2,cmd,f"<Items><ErrorCode>{err}</ErrorCode></Items>",77)
            self.net.recv.side_effect=[raw[:16],raw[16:]]
            self.assertEqual(posture.read_ack(self.net,77,"stand")[0],expected)
        self.net.recv.side_effect=[raw[:16]]
        with self.assertRaises(ValueError):
            posture.read_ack(self.net,1,"stand")
