"""Offline parser and lifecycle checks. No device requests or media files."""
import io
import json
from time import monotonic
import unittest
from unittest.mock import patch

import camera_hub


class CameraTests(unittest.TestCase):
    def test_find_frames_across_split_markers(self):
        marker = b"\xff\xd8\xff\xc0\x00\x11\x08\x01\xe0\x02\x80\xff\xd9"
        class ByteStream(io.BytesIO):
            def read(self, n):
                return super().read(1)
        pipe = ByteStream(b"skip" + marker + marker + marker[:-3])
        self.assertEqual(list(camera_hub._frames(pipe)), [(marker, 640, 480)] * 2)

    def test_no_fallback_on_missing_source(self):
        cam = camera_hub.CameraHub()
        self.assertEqual(cam.frame(), (0, None))
        self.assertIsNone(cam.wait_frame(0, timeout=0.01)[1])
        with patch("camera_hub._open_stream", side_effect=OSError("offline")):
            try:
                cam.start()
                with cam._cv:
                    self.assertTrue(cam._cv.wait_for(lambda: cam.snapshot()["status"] == "offline", 2))
                self.assertEqual(cam.frame(), (0, None))
                self.assertEqual(cam.snapshot()["error"], "offline")
                json.dumps(cam.snapshot(), allow_nan=False)
            finally:
                cam.stop()
            self.assertFalse(cam._thread.is_alive())

    def test_stale_and_stopped_hide_old_frame(self):
        cam = camera_hub.CameraHub()
        cam._frame, cam._seq, cam._when = b"expired", 19, monotonic() - 10
        cam._state = "live"
        self.assertFalse(cam.snapshot()["online"])
        self.assertEqual(cam.frame(), (19, None))
        self.assertEqual(cam.snapshot()["status"], "offline")
        cam.stop()
        self.assertEqual(cam.snapshot()["status"], "stopped")
        self.assertIsNone(cam._frame)

    def test_off_subnet_route_does_not_open_stream(self):
        with patch("camera_hub.socket.socket") as fake, patch("camera_hub.subprocess.Popen") as process:
            fake.return_value.__enter__.return_value.getsockname.return_value = ("10.0.0.2", 5000)
            with self.assertRaises(OSError):
                camera_hub._open_stream()
            process.assert_not_called()


if __name__ == "__main__":
    unittest.main()
