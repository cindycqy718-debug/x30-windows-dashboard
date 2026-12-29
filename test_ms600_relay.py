"""Offline relay tests. Fake tty, UDP, procfs, and MS600 reader."""
import io
import json
import stat
import sys
import unittest
from x30_settings import PC_IP
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import ms600_relay as relay

PORT = "/dev/ttyUSB2"
ARGS = (PORT, 9600, 7, "192.168.1.105")
# poll6 is mocked after its frame validation boundary. Relay preserves all bytes.
FRAMES = [bytes((7, 3, 28)) + bytes([n])*30 for n in range(6)]
FIRST = b"MS6R\x07\x00\x00\x00\x01" + b"".join(FRAMES)


class RelayTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.reader = MagicMock()
        stack.enter_context(patch.dict(sys.modules, ms600_reader=self.reader))
        self.socket = stack.enter_context(patch.object(relay.socket, "socket"))
        self.udp = self.socket.return_value.__enter__.return_value
        self.udp.sendto.side_effect = lambda data, dest: len(data)
        self.holders = stack.enter_context(patch.object(relay, "_holders", return_value=([], False)))
        self.claim = stack.enter_context(patch.object(relay, "_claim"))
        stack.enter_context(patch.object(sys, "platform", "linux"))
        self.err = stack.enter_context(redirect_stderr(io.StringIO()))
        self.out = stack.enter_context(redirect_stdout(io.StringIO()))
        self.cancel = MagicMock()
        self.cancel.is_set.return_value = False
        self.cancel.wait.return_value = True
        self.reader.poll6.return_value = FRAMES

    def test_unicast_order_exclusive_and_minimum_interval(self):
        self.cancel.wait.side_effect = [False, True]
        relay.relay(*ARGS, self.cancel, confirm_free_port=True)
        self.udp.bind.assert_called_once_with((ARGS[3], 0))
        self.assertEqual(self.udp.sendto.call_args_list, [
            call(FIRST, (PC_IP, 48306)),
            call(FIRST[:8]+b"\x02"+FIRST[9:], (PC_IP, 48306))])
        self.assertEqual(self.cancel.wait.call_args_list, [call(1), call(1)])
        self.assertTrue(self.reader.serial.Serial.call_args.kwargs["exclusive"])
        dev = self.reader.serial.Serial.return_value.__enter__.return_value
        self.claim.assert_called_once_with(dev.fileno())
        self.assertEqual(self.holders.call_args_list, [call(PORT, None), call(PORT, dev.fileno())])
        self.reader.poll6.assert_called_with(dev, 7, 9600, self.cancel)
        self.assertEqual(self.out.getvalue(), "")

    def test_stdio_only(self):
        self.holders.return_value = ([], True)
        relay.relay(*ARGS, self.cancel, confirm_free_port=True, stdio=True)
        self.socket.assert_not_called()
        self.assertEqual(self.out.getvalue(), "MS600 " + FIRST.hex() + "\n")
        self.assertIn("部分进程不可见", self.err.getvalue())

    def test_busy_or_unconfirmed_never_opens_serial(self):
        with self.assertRaises(ValueError):
            relay.relay(*ARGS, self.cancel)
        self.holders.return_value = ([209], False)
        with self.assertRaisesRegex(ValueError, "209"):
            relay.relay(*ARGS, self.cancel, confirm_free_port=True)
        self.reader.serial.Serial.assert_not_called()
        self.udp.sendto.assert_not_called()

    def test_race_after_open_does_not_poll(self):
        self.holders.side_effect = [([], False), ([117], False)]
        with self.assertRaisesRegex(ValueError, "117"):
            relay.relay(*ARGS, self.cancel, confirm_free_port=True)
        self.reader.poll6.assert_not_called()
        self.reader.serial.Serial.return_value.__exit__.assert_called_once()

    def test_poll_error_ends_without_retry(self):
        self.reader.poll6.side_effect = OSError("line down")
        with self.assertRaises(OSError):
            relay.relay(*ARGS, self.cancel, confirm_free_port=True)
        self.reader.poll6.assert_called_once()
        self.udp.sendto.assert_not_called()

    def test_no_incomplete_or_wrong_function_frame(self):
        for frames in (FRAMES[:5], FRAMES[:5]+[b"short"], FRAMES[:5]+[b"\x07\x06"+bytes(31)]):
            with self.assertRaises(ValueError):
                relay._packet(7, 1, frames)

    def test_allowed_inputs(self):
        for i, value in ((0, "/dev/ttyUSB0/../ttyS0"), (1, 100), (2, 0), (2, 248), (3, "127.0.0.1")):
            args = list(ARGS)
            args[i] = value
            with self.assertRaises(ValueError):
                relay.relay(*args, self.cancel, confirm_free_port=True)
        self.socket.assert_not_called()
        self.reader.serial.Serial.assert_not_called()

    def test_json_inventory_is_read_only(self):
        self.holders.return_value = ([36], True)
        with patch.object(relay.glob, "glob", side_effect=[[PORT], []]):
            self.assertEqual(relay.main(["--list-ports"]), 0)
        self.assertEqual(json.loads(self.out.getvalue()), [
            dict(port=PORT, busy=True, partial=True, pids=[36], error="")])
        self.reader.serial.Serial.assert_not_called()
        self.socket.assert_not_called()

    def test_cli_requires_full_confirmation_option(self):
        args = ["--port", PORT, "--source", ARGS[3], "--baud", "9600", "--address", "7", "--stdio"]
        with patch.object(relay.signal, "signal"), patch.object(relay, "relay") as run:
            for extra in ([], ["--confirm"]):
                with self.assertRaises(SystemExit):
                    relay.main(args + extra)
            run.assert_not_called()
            self.assertEqual(relay.main(args + ["--confirm-free-port"]), 0)
            self.assertTrue(run.call_args.kwargs["stdio"])
            self.assertTrue(run.call_args.kwargs["confirm_free_port"])

    def test_cancel_during_poll_discards_bundle(self):
        self.cancel.is_set.side_effect = [False, False, False, True]
        relay.relay(*ARGS, self.cancel, confirm_free_port=True)
        self.reader.poll6.assert_called_once()
        self.udp.sendto.assert_not_called()


class ProcTests(unittest.TestCase):
    def test_busy_by_device_number_ignore_only_own_fd(self):
        device = SimpleNamespace(st_mode=stat.S_IFCHR, st_rdev=200)
        proc = MagicMock()
        proc.lstat.return_value = proc.fstat.return_value = proc.stat.return_value = device
        proc.getpid.return_value = 15
        proc.listdir.side_effect = [["15", "self", "27", "36"], ["7"], ["9"], PermissionError()]
        with patch.object(relay, "os", proc):
            self.assertEqual(relay._holders(PORT, 7), ([27], True))


if __name__ == "__main__":
    unittest.main()
