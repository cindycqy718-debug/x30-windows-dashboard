"""One live RTSP session for all browser viewers, with no disk frame buffer."""
from collections import deque
from pathlib import Path
from importlib.util import find_spec
from x30_settings import PC_IP
import shutil
import socket
import struct
import subprocess
import threading
from time import monotonic

_HOST = "192.168.1.105"
_SOURCE = f"rtsp://{_HOST}:8554/test"
_ROOT = Path(__file__).resolve().parent
_BUNDLED = _ROOT / "tools" / "camera" / "imageio_ffmpeg" / "binaries"
_MAX_JPG = 5 * 1024 * 1024
_STALE = 1.2


def _decoder():
    binary = next(_BUNDLED.glob("ffmpeg*.exe"), None)
    if not binary and find_spec("imageio_ffmpeg"):
        import imageio_ffmpeg
        binary = imageio_ffmpeg.get_ffmpeg_exe()
    binary = binary or shutil.which("ffmpeg")
    if not binary:
        raise FileNotFoundError("未找到 FFmpeg，请按 tools/camera 中的依赖清单安装。")
    return str(binary)


def _check_route():
    # A UDP connect asks the local network stack which source it would use.
    # It does not send a packet to the camera.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect((_HOST, 8554))
        ip = probe.getsockname()[0]
    if ip != PC_IP:
        raise OSError("未找到 X30 直连路径，检查 USB 网卡和 192.168.1.x 静态地址。")


def _open_stream():
    _check_route()
    args = [
        _decoder(), "-hide_banner", "-loglevel", "error", "-nostdin",
        "-rtsp_transport", "tcp", "-allowed_media_types", "video",
        "-timeout", "3000000", "-flags", "low_delay", "-analyzeduration", "100000",
        "-probesize", "65536", "-threads", "2", "-i", _SOURCE,
        "-map", "0:v:0", "-an", "-sn", "-dn",
        "-fps_mode", "passthrough", "-pix_fmt", "yuvj420p", "-c:v", "mjpeg",
        "-q:v", "4", "-threads", "2", "-f", "image2pipe", "-flush_packets", "1", "pipe:1",
    ]
    return subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, bufsize=0,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _frames(pipe):
    # FFmpeg's baseline MJPEG output has no embedded EXIF thumbnail.
    pending = bytearray()
    while True:
        chunk = pipe.read(65536)
        if not chunk:
            return
        pending.extend(chunk)
        while True:
            first = pending.find(b"\xff\xd8")
            if first < 0:
                del pending[:-1]
                break
            if first:
                del pending[:first]
            last = pending.find(b"\xff\xd9", 2)
            if last < 0:
                if len(pending) > _MAX_JPG:
                    raise ValueError("视频帧过大或编码异常")
                break
            frame = bytes(pending[:last + 2])
            del pending[:last + 2]
            # Baseline SOF0: marker, size, precision, height, width.
            marker = frame.find(b"\xff\xc0")
            if marker >= 2 and marker + 9 <= len(frame):
                h, w = struct.unpack_from(">HH", frame, marker + 5)
                if w and h:
                    yield frame, w, h


class CameraHub:
    """Latest-frame camera relay. Slow viewers skip frames and never stall acquisition."""

    def __init__(self):
        self._cv = threading.Condition()
        self._thread = None
        self._stopping = True
        self._generation = 0
        self._frame = None
        self._seq = 0
        self._when = None
        self._width = self._height = 0
        self._times = deque(maxlen=60)
        self._state = "stopped"
        self._error = ""

    def start(self):
        with self._cv:
            if self._thread and self._thread.is_alive():
                return
            self._stopping = False
            self._clear("connecting")
            self._thread = threading.Thread(target=self._run, name="X30-RTSP", daemon=True)
            self._thread.start()

    def stop(self):
        with self._cv:
            self._stopping = True
            self._generation += 1
            self._clear("stopped")
            thread = self._thread
        if thread and thread is not threading.current_thread():
            thread.join(timeout=4)

    def reconnect(self):
        with self._cv:
            if self._stopping:
                self.start()
                return
            self._generation += 1
            self._clear("connecting")

    def _clear(self, state, error=""):
        self._frame = None
        self._times.clear()
        self._state, self._error = state, error
        self._cv.notify_all()

    def _fresh(self, now):
        return self._frame is not None and now - self._when <= _STALE

    def frame(self):
        with self._cv:
            return self._seq, (self._frame if self._fresh(monotonic()) else None)

    def wait_frame(self, last_seq, timeout=1.0):
        """Return the newest frame. On timeout or offline return (seq, None)."""
        with self._cv:
            self._cv.wait_for(lambda: self._stopping or
                              (self._seq != last_seq and self._fresh(monotonic())), timeout)
            if self._seq == last_seq:
                return self._seq, None
            return self.frame()

    def snapshot(self):
        with self._cv:
            now = monotonic()
            online = self._fresh(now)
            age = None if self._when is None else round((now - self._when) * 1000)
            stale = not online and self._state == "live"
            fps = 0.0
            if online and len(self._times) >= 5:
                dt = self._times[-1] - self._times[0]
                if dt >= 0.15:
                    fps = round((len(self._times) - 1) / dt, 1)
            return dict(online=online, status="offline" if stale else self._state,
                        source=_SOURCE, codec="H.264", width=self._width, height=self._height,
                        fps=fps, age_ms=age, seq=self._seq,
                        error="前摄帧超时" if stale else self._error)

    def _publish(self, generation, pipe, errors):
        try:
            for jpeg, width, height in _frames(pipe):
                with self._cv:
                    if generation != self._generation or self._stopping:
                        return
                    self._frame = jpeg
                    self._width, self._height = width, height
                    self._when = monotonic()
                    self._times.append(self._when)
                    self._seq += 1
                    self._state, self._error = "live", ""
                    self._cv.notify_all()
        except (ValueError, OSError) as exc:
            errors.append(str(exc))

    def _session(self, generation):
        err = deque(maxlen=5)
        with _open_stream() as proc:
            def read_errors():
                for line in iter(proc.stderr.readline, b""):
                    err.append(line.decode("utf-8", "replace").strip()[:250])
            reader = threading.Thread(target=self._publish, args=(generation, proc.stdout, err),
                                      name="X30-JPEG", daemon=True)
            logger = threading.Thread(target=read_errors, name="X30-RTSP-error", daemon=True)
            reader.start()
            logger.start()
            started = monotonic()
            timed_out = False
            try:
                with self._cv:
                    while reader.is_alive() and generation == self._generation and not self._stopping:
                        deadline = self._when + 3 if self._frame is not None else started + 8
                        if monotonic() > deadline:
                            timed_out = True
                            break
                        self._cv.wait(timeout=0.25)
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=2)
                reader.join(timeout=0.5)
                logger.join(timeout=0.5)
        detail = " ".join(err).lower()
        if "404" in detail:
            return "前摄 RTSP 路径不可用（404）"
        if "401" in detail or "403" in detail:
            return "前摄 RTSP 需要设备授权"
        if timed_out or "timed out" in detail:
            return "前摄连接或视频帧超时"
        if "refused" in detail:
            return "前摄 RTSP 服务拒绝连接"
        return "前摄视频中断，等待重连"

    def _run(self):
        delay = 1
        while True:
            with self._cv:
                if self._stopping:
                    return
                generation, initial_seq = self._generation, self._seq
                self._clear("connecting", self._error)
            try:
                reason = self._session(generation)
            except (OSError, subprocess.SubprocessError) as exc:
                reason = str(exc)[:240]
            with self._cv:
                if self._stopping:
                    return
                if generation != self._generation:
                    delay = 1
                    continue
                self._clear("offline", reason)
                if self._seq != initial_seq:
                    delay = 1
                self._cv.wait_for(lambda: self._stopping or generation != self._generation, delay)
                delay = min(delay * 2, 8)
