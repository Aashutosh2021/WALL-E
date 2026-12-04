"""WALL-E — Low-Latency Autonomous Multimodal Voice & Vision Engine."""

import socket

_orig_getaddrinfo = socket.getaddrinfo


def _ipv4_getaddrinfo(*args, **kwargs):
    res = _orig_getaddrinfo(*args, **kwargs)
    ipv4 = [r for r in res if r[0] == socket.AF_INET]
    return ipv4 if ipv4 else res


socket.getaddrinfo = _ipv4_getaddrinfo

import os
import re
import json
import time
import queue
import base64
import shutil
import logging
import asyncio
import inspect
import threading
import subprocess
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import sounddevice as sd
import websockets
import aiohttp

try:
    import orjson

    dumps = lambda x: orjson.dumps(x).decode()
    loads = orjson.loads
except ImportError:
    dumps = json.dumps
    loads = json.loads

from dotenv import load_dotenv

load_dotenv(override=True)

from prompts import AGENT_INSTRUCTION
from tools import send_uart_command, TOOL_MAP, close_tools
from conversation_memory import (
    init_db,
    save_message,
    format_recent_context,
    format_user_facts,
    close as close_memory,
)


def _env_bool(name, default="0"):
    return str(os.getenv(name, default)).strip().lower() in {"1", "true", "yes", "on"}


LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("WALL-E")

BASE = os.path.dirname(os.path.abspath(__file__))
init_db()

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
API_KEY = os.getenv("GOOGLE_API_KEY", "").strip()
MODEL = os.getenv(
    "GEMINI_LIVE_MODEL",
    "models/gemini-2.5-flash-native-audio-preview-12-2025",
).strip()
if not MODEL.startswith("models/"):
    MODEL = f"models/{MODEL}"

WS_URL = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta."
    f"GenerativeService.BidiGenerateContent?key={API_KEY}"
)

AGENT_NAME = os.getenv("ROBOT_NAME", "WALL-E").strip().strip("'\"")
USER_NAME = os.getenv("USER_NAME", "Aashutosh").strip().strip("'\"")

MIC_RATE = 16_000
SPK_RATE = 24_000

try:
    MIC_CHUNK_MS = float(os.getenv("MIC_CHUNK_MS", "32"))
except Exception:
    MIC_CHUNK_MS = 32.0

try:
    MIC_CHUNK = max(160, int(os.getenv("MIC_CHUNK", str(int(MIC_RATE * MIC_CHUNK_MS / 1000.0)))))
except Exception:
    MIC_CHUNK = 512

try:
    ECHO_TAIL_MS = int(os.getenv("ECHO_TAIL_MS", "260"))
except Exception:
    ECHO_TAIL_MS = 260

ALLOW_BARGE_IN = _env_bool("ALLOW_BARGE_IN", "0")
ENABLE_VISION = _env_bool("ENABLE_VISION", "1")
ENABLE_ESP32_IMAGE = _env_bool("ENABLE_ESP32_IMAGE", "0")
ENABLE_GREETING = _env_bool("ENABLE_GREETING", "1")
ENABLE_AUTONOMY = _env_bool("ENABLE_AUTONOMY", "1")

VOICE_NAME = os.getenv("VOICE_NAME", "Puck").strip()
# Cap injected turns to 8 even if .env sets a large number to avoid TTFT slowdown
MEMORY_TURNS = max(2, min(int(os.getenv("MEMORY_TURNS", "6")), 8))
AUTONOMOUS_IDLE_SECONDS = max(25, int(os.getenv("AUTONOMOUS_IDLE_SEC", "65")))

VOICE_GATE_RMS = float(os.getenv("VOICE_GATE_RMS", "50.0"))
VOICE_GATE_RMS_SQ = int(VOICE_GATE_RMS * VOICE_GATE_RMS)
DIGITAL_GAIN = float(os.getenv("DIGITAL_GAIN", "1.6"))
GAIN_Q8 = int(round(DIGITAL_GAIN * 256))
# Keep gate open ~440ms across inter-word pauses
VOICE_HOLD_CHUNKS = max(8, int(round(440.0 / (MIC_CHUNK * 1000.0 / MIC_RATE))))

SESSION_ID = os.getenv("WALLE_SESSION_ID", "") or time.strftime("%Y%m%d-%H%M%S")

OLLAMA_CLOUD_URL = os.getenv("OLLAMA_CLOUD_URL", "https://ollama.com").rstrip("/")
OLLAMA_API_KEY = os.getenv("OLLAMA_API_KEY", "").strip()
OLLAMA_VISION_MODEL = os.getenv("OLLAMA_VISION_MODEL", "").strip()

# ---------------------------------------------------------------------------
# Executors & Runtime State
# ---------------------------------------------------------------------------
uart_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="uart")
camera_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="camera")

_current_eye = None
_last_user_audio_ts = time.monotonic()
_motor_busy_until = 0.0
_image_sent_to_esp32 = False

ACTION_ONLY_TOOLS = {"set_eye_emotion", "move_robot", "remember_fact"}


def _stamp():
    return time.strftime("%H:%M:%S.") + f"{int((time.time() % 1) * 1000):03d}"


def log_user(text):
    text = (text or "").strip()
    if text:
        logger.info("👤 USER [%s] | %s", _stamp(), text)


def log_ai(text):
    text = (text or "").strip()
    if text:
        logger.info("🤖 AI [%s] | %s", _stamp(), text)


def log_tool(name, args):
    logger.info("🛠️ TOOL CALL [%s] | %s | args=%s", _stamp(), name, args)


def merge_transcripts(old_text, new_text):
    old_clean = (old_text or "").strip()
    new_clean = (new_text or "").strip()
    if not old_clean:
        return new_clean
    if not new_clean:
        return old_clean
    if new_clean.startswith(old_clean):
        return new_clean
    max_overlap = min(len(old_clean), len(new_clean))
    for i in range(max_overlap, 0, -1):
        if old_clean.endswith(new_clean[:i]):
            return old_clean + new_clean[i:]
    return old_clean + " " + new_clean


def eye(state):
    global _current_eye
    valid = {
        "BOOT",
        "IDLE",
        "LISTEN",
        "THINK",
        "SPEAK",
        "EYES_TALKING",
        "EYES_NORMAL",
        "HAPPY",
        "SAD",
        "ANGRY",
    }
    if state not in valid or state == _current_eye:
        return
    _current_eye = state
    logger.info("👁️ EYE | %s", state)
    try:
        uart_executor.submit(send_uart_command, state)
    except Exception as e:
        logger.debug("Eye UART submit failed: %s", e)


# ---------------------------------------------------------------------------
# Persistent Warm Camera
# ---------------------------------------------------------------------------
try:
    from picamera2 import Picamera2

    HAS_PICAM2 = True
except ImportError:
    Picamera2 = None
    HAS_PICAM2 = False

HAS_RPICAM = shutil.which("rpicam-still") is not None
HAS_LIBCAMERA = shutil.which("libcamera-still") is not None


class Camera:
    def __init__(self):
        self.picam = None
        self.cap = None

        if HAS_PICAM2:
            try:
                self.picam = Picamera2()
                cfg = self.picam.create_video_configuration(
                    main={"size": (320, 240), "format": "RGB888"},
                    buffer_count=2,
                )
                self.picam.configure(cfg)
                self.picam.start()
                time.sleep(0.1)
                logger.info("📷 Camera READY | persistent picamera2 video | 320x240")
            except Exception as e:
                logger.warning("picamera2 unavailable: %s", e)
                self.picam = None

        if self.picam is None:
            logger.info(
                "📷 Camera fallback | %s",
                "rpicam-still"
                if HAS_RPICAM
                else "libcamera-still"
                if HAS_LIBCAMERA
                else "OpenCV",
            )

    def _open_cv_cap(self, cv2):
        if self.cap is not None:
            try:
                self.cap.release()
            except Exception:
                pass
        cap = cv2.VideoCapture(0)
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, 320)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 240)
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        self.cap = cap

    def grab(self, quiet=False):
        """Capture a fresh 320x240 JPEG frame with stale-buffer flush."""
        t0 = time.monotonic()
        try:
            import cv2

            if self.picam is not None:
                # Flush 1 queued buffer on video stream for immediate fresh frame
                self.picam.capture_array("main")
                frame = self.picam.capture_array("main")
                ok, buf = cv2.imencode(
                    ".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 55]
                )
                if not ok:
                    return None
                jpeg = buf.tobytes()
                if not quiet:
                    logger.info(
                        "📷 CAMERA CAPTURED | %d bytes | %.0f ms",
                        len(jpeg),
                        (time.monotonic() - t0) * 1000.0,
                    )
                return jpeg

            if HAS_RPICAM or HAS_LIBCAMERA:
                cmd = [
                    "rpicam-still" if HAS_RPICAM else "libcamera-still",
                    "--output", "-",
                    "--width", "320",
                    "--height", "240",
                    "--quality", "55",
                    "--nopreview",
                    "--immediate",
                    "--encoding", "jpg",
                    "--timeout", "1",
                ]
                r = subprocess.run(cmd, capture_output=True, timeout=3)
                if r.returncode == 0 and len(r.stdout) > 100:
                    if not quiet:
                        logger.info(
                            "📷 CAMERA CAPTURED | %d bytes | %.0f ms",
                            len(r.stdout),
                            (time.monotonic() - t0) * 1000.0,
                        )
                    return r.stdout
                return None

            if self.cap is None or not self.cap.isOpened():
                self._open_cv_cap(cv2)

            self.cap.grab()
            ok, frame = self.cap.read()
            if not ok:
                # Self-heal once if USB/laptop camera handle went stale
                self._open_cv_cap(cv2)
                ok, frame = self.cap.read()
                if not ok:
                    return None

            ok, buf = cv2.imencode(
                ".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 55]
            )
            if not ok:
                return None

            jpeg = buf.tobytes()
            if not quiet:
                logger.info(
                    "📷 CAMERA CAPTURED | %d bytes | %.0f ms",
                    len(jpeg),
                    (time.monotonic() - t0) * 1000.0,
                )
            return jpeg

        except Exception as e:
            if not quiet:
                logger.warning("❌ CAMERA CAPTURE FAILED | %s", e)
            return None

    def close(self):
        if self.picam:
            try:
                self.picam.stop()
                self.picam.close()
            except Exception:
                pass
            self.picam = None
        if self.cap:
            try:
                self.cap.release()
            except Exception:
                pass
            self.cap = None


_camera = None
_camera_lock = threading.Lock()


def get_camera():
    global _camera
    if _camera is None:
        with _camera_lock:
            if _camera is None:
                _camera = Camera()
    return _camera


# ---------------------------------------------------------------------------
# Bounded Monotonic TTL Queues
# ---------------------------------------------------------------------------
class BoundedTimeQueue:
    def __init__(self, maxsize, ttl_seconds):
        self.ttl = ttl_seconds
        self.queue = queue.Queue(maxsize=maxsize)
        self.lock = threading.Lock()

    def put(self, item):
        now = time.monotonic()
        with self.lock:
            if self.queue.full():
                try:
                    self.queue.get_nowait()
                except queue.Empty:
                    pass
            self.queue.put_nowait((item, now))

    def get(self, timeout=0.015):
        while True:
            item_data, ts = self.queue.get(timeout=timeout)
            age = time.monotonic() - ts
            if age < self.ttl:
                return item_data
            logger.warning("⏱️ Speaker queue dropped stale chunk | age=%.2fs", age)

    def empty(self):
        return self.queue.empty()

    def flush(self):
        with self.lock:
            while not self.queue.empty():
                try:
                    self.queue.get_nowait()
                except queue.Empty:
                    break


class AsyncBoundedTimeQueue:
    def __init__(self, maxsize, ttl_seconds):
        self.ttl = ttl_seconds
        self.queue = asyncio.Queue(maxsize=maxsize)

    def put_nowait(self, item):
        if self.queue.full():
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        self.queue.put_nowait((item, time.monotonic()))

    async def get(self):
        while True:
            item_data, ts = await self.queue.get()
            if (time.monotonic() - ts) < self.ttl:
                return item_data

    def get_fresh_nowait(self):
        while not self.queue.empty():
            item_data, ts = self.queue.get_nowait()
            if (time.monotonic() - ts) < self.ttl:
                return item_data
        return None

    def clear(self):
        while not self.queue.empty():
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:
                break


# ---------------------------------------------------------------------------
# Zero-Underrun ALSA / PortAudio Speaker Worker
# ---------------------------------------------------------------------------
def _upsample_24k_mono_to_48k_stereo(raw_pcm_bytes: bytes) -> bytes:
    pcm = np.frombuffer(raw_pcm_bytes, dtype=np.int16)
    if len(pcm) == 0:
        return b""
    # Repeating each 24kHz mono int16 4x yields [L0, R0, L0, R0] = interleaved 48kHz stereo in 1 C op
    return np.repeat(pcm, 4).tobytes()


class Speaker:
    # 60ms initial jitter pre-buffer + 40ms steady-state ALSA write slices at 24kHz mono (2 bytes/sample)
    PREBUF_BYTES = int(SPK_RATE * 0.06) * 2   # 2880 bytes
    WRITE_BYTES = int(SPK_RATE * 0.04) * 2    # 1920 bytes

    def __init__(self):
        self._q = BoundedTimeQueue(
            maxsize=int(os.getenv("SPK_QUEUE_MAX", "500")),
            ttl_seconds=float(os.getenv("SPK_QUEUE_TTL", "30.0")),
        )
        self._stop = threading.Event()
        self._playing = threading.Event()
        self._clear_seq = 0
        self._last_wrote = 0.0
        self._lock = threading.Lock()
        self.stream = None
        self._is_stereo_48k = False

        threading.Thread(
            target=self._run,
            daemon=True,
            name="Speaker-Player",
        ).start()

    def play(self, raw_pcm: bytes):
        if len(raw_pcm) % 2:
            raw_pcm = raw_pcm[:-1]
        if raw_pcm:
            self._q.put(raw_pcm)

    def is_active(self):
        if self._playing.is_set() or not self._q.empty():
            return True
        with self._lock:
            tail_elapsed = time.monotonic() - self._last_wrote
        return tail_elapsed < (ECHO_TAIL_MS / 1000.0)

    def clear(self):
        with self._lock:
            self._clear_seq += 1
            self._last_wrote = 0.0
        self._q.flush()
        self._playing.clear()

    def stop(self):
        self._stop.set()
        self.clear()
        if self.stream:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass
            self.stream = None

    def _open_stream(self):
        spk_dev = os.getenv("SPEAKER_DEVICE", "").strip() or None
        # 1. Prefer native 24kHz Mono with PortAudio adaptive blocksize=0 & 120ms ring buffer (zero Python resampling!)
        for dev in ([spk_dev] if spk_dev is not None else [None]):
            try:
                s = sd.RawOutputStream(
                    samplerate=SPK_RATE,
                    channels=1,
                    dtype="int16",
                    blocksize=0,
                    latency=0.12,
                    device=dev,
                )
                s.start()
                self._is_stereo_48k = False
                logger.info("🔊 Speaker READY | 24000 Hz Mono | latency=120ms | dev=%s", dev)
                return s
            except Exception:
                pass

        # 2. Fallback to 48kHz Stereo for strict PulseAudio / BlueALSA sinks that reject 24kHz mono
        for dev in ([spk_dev] if spk_dev is not None else ["pulse", None] if os.name != "nt" else [None]):
            try:
                s = sd.RawOutputStream(
                    samplerate=48_000,
                    channels=2,
                    dtype="int16",
                    blocksize=0,
                    latency=0.12,
                    device=dev,
                )
                s.start()
                self._is_stereo_48k = True
                logger.info("🔊 Speaker READY | 48000 Hz Stereo fallback | dev=%s", dev)
                return s
            except Exception as e:
                last_err = e

        logger.warning("Speaker stream unavailable: %s", locals().get("last_err"))
        return None

    def _write_pcm(self, raw_24k: bytes):
        if not raw_24k:
            return
        if self.stream is None:
            self.stream = self._open_stream()
            if self.stream is None:
                time.sleep(0.15)
                return

        out = _upsample_24k_mono_to_48k_stereo(raw_24k) if self._is_stereo_48k else raw_24k
        self._playing.set()
        with self._lock:
            self._last_wrote = time.monotonic()
        try:
            self.stream.write(out)
            with self._lock:
                self._last_wrote = time.monotonic()
        except Exception as e:
            logger.warning("Speaker write error: %s", e)
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass
            self.stream = None

    def _run(self):
        self.stream = self._open_stream()
        pending = bytearray()
        burst_started = False
        first_chunk_ts = 0.0
        seen_seq = self._clear_seq

        while not self._stop.is_set():
            if seen_seq != self._clear_seq:
                pending.clear()
                burst_started = False
                seen_seq = self._clear_seq

            try:
                chunk = self._q.get(timeout=0.012)
                if not pending:
                    first_chunk_ts = time.monotonic()
                pending.extend(chunk)
                # Drain any immediately available siblings without blocking
                while len(pending) < self.PREBUF_BYTES * 2:
                    try:
                        nxt, ts = self._q.queue.get_nowait()
                        if (time.monotonic() - ts) < self._q.ttl:
                            pending.extend(nxt)
                    except queue.Empty:
                        break
            except queue.Empty:
                if pending:
                    # Flush short utterances or trailing tail once queue goes idle
                    if burst_started or (time.monotonic() - first_chunk_ts) >= 0.035:
                        burst_started = True
                        self._write_pcm(bytes(pending))
                        pending.clear()
                elif self._playing.is_set() and (time.monotonic() - self._last_wrote) > 0.18:
                    self._playing.clear()
                    burst_started = False
                continue
            except Exception:
                continue

            if not burst_started:
                if len(pending) < self.PREBUF_BYTES and (time.monotonic() - first_chunk_ts) < 0.05:
                    continue
                burst_started = True

            while len(pending) >= self.WRITE_BYTES:
                if seen_seq != self._clear_seq:
                    pending.clear()
                    burst_started = False
                    break
                block = bytes(pending[: self.WRITE_BYTES])
                del pending[: self.WRITE_BYTES]
                self._write_pcm(block)


# ---------------------------------------------------------------------------
# Ultra-Light Microphone Capture (Integer DSP in PortAudio Thread)
# ---------------------------------------------------------------------------
class MicCapture:
    def __init__(self, loop, speaker):
        self._loop = loop
        self._speaker = speaker
        self._q = AsyncBoundedTimeQueue(
            maxsize=int(os.getenv("MIC_QUEUE_MAX", "80")),
            ttl_seconds=float(os.getenv("MIC_QUEUE_TTL", "1.2")),
        )
        self._stream = None
        self._active_rate = MIC_RATE
        self._response_in_progress = False
        self._tool_in_progress = False
        self._response_lock_ts = 0.0
        self._voice_hold = 0

    @property
    def tool_in_progress(self):
        return self._tool_in_progress

    @tool_in_progress.setter
    def tool_in_progress(self, val: bool):
        self._tool_in_progress = bool(val)
        if val:
            self._response_lock_ts = time.monotonic()

    @property
    def response_in_progress(self):
        if self._tool_in_progress:
            return True
        if self._response_in_progress and not self._speaker.is_active():
            if (time.monotonic() - self._response_lock_ts) > 4.0:
                self._response_in_progress = False
        return self._response_in_progress

    @response_in_progress.setter
    def response_in_progress(self, val: bool):
        self._response_in_progress = bool(val)
        if val:
            self._response_lock_ts = time.monotonic()

    @property
    def queue(self):
        return self._q

    def clear_queue(self):
        self._q.clear()
        self._voice_hold = 0

    def _safe_put(self, pcm_bytes: bytes):
        try:
            self._q.put_nowait(pcm_bytes)
        except Exception:
            pass

    def start(self):
        self.clear_queue()

        def _cb(indata, frames, time_info, status):
            global _last_user_audio_ts
            try:
                if (
                    self._speaker.is_active() or self.response_in_progress
                ) and not ALLOW_BARGE_IN:
                    self._voice_hold = 0
                    return

                # Fast integer path for standard 16kHz mono int16 (zero float allocations!)
                if self._active_rate == MIC_RATE and (
                    indata.ndim == 1 or indata.shape[1] == 1
                ):
                    mono16 = indata[:, 0] if indata.ndim > 1 else indata
                    n = len(mono16)
                    if n == 0:
                        return
                    pcm32 = mono16.astype(np.int32)
                    rms_sq = int(np.dot(pcm32, pcm32)) // n

                    if rms_sq >= VOICE_GATE_RMS_SQ:
                        _last_user_audio_ts = time.monotonic()
                        self._voice_hold = VOICE_HOLD_CHUNKS
                        out16 = np.clip((pcm32 * GAIN_Q8) >> 8, -32768, 32767).astype(np.int16)
                    elif self._voice_hold > 0:
                        self._voice_hold -= 1
                        out16 = np.clip((pcm32 * GAIN_Q8) >> 8, -32768, 32767).astype(np.int16)
                    else:
                        # Arithmetic right-shift >> 6 (~0.015x) damps background hum in 1 CPU cycle
                        out16 = mono16 >> 6

                    self._loop.call_soon_threadsafe(self._safe_put, out16.tobytes())
                    return

                # Fallback resampler for non-16kHz / multi-channel USB mics
                if indata.ndim > 1 and indata.shape[1] > 1:
                    mono = np.mean(indata.astype(np.float32), axis=1)
                else:
                    mono = indata.flatten().astype(np.float32)
                if len(mono) == 0:
                    return

                target_samples = int(len(mono) * MIC_RATE / self._active_rate)
                if target_samples <= 0:
                    return
                mono = np.interp(
                    np.linspace(0, len(mono) - 1, target_samples),
                    np.linspace(0, len(mono) - 1, len(mono)),
                    mono,
                )
                rms_sq = float(np.mean(np.square(mono)))
                if rms_sq >= VOICE_GATE_RMS_SQ:
                    _last_user_audio_ts = time.monotonic()
                    self._voice_hold = VOICE_HOLD_CHUNKS
                    mono = np.clip(mono * DIGITAL_GAIN, -32768, 32767)
                elif self._voice_hold > 0:
                    self._voice_hold -= 1
                    mono = np.clip(mono * DIGITAL_GAIN, -32768, 32767)
                else:
                    mono = mono * 0.02

                pcm_bytes = mono.astype(np.int16).tobytes()
                self._loop.call_soon_threadsafe(self._safe_put, pcm_bytes)
            except Exception:
                pass

        mic_env = os.getenv("MIC_DEVICE", "").strip()
        devices_to_try = []
        if mic_env:
            devices_to_try.append(int(mic_env) if mic_env.isdigit() else mic_env)
        try:
            default_input = sd.default.device[0]
            if default_input is not None and default_input >= 0 and default_input not in devices_to_try:
                devices_to_try.append(default_input)
            for idx, dev in enumerate(sd.query_devices()):
                if dev.get("max_input_channels", 0) > 0 and idx not in devices_to_try:
                    devices_to_try.append(idx)
        except Exception:
            if not devices_to_try:
                devices_to_try = [None]

        if not devices_to_try:
            devices_to_try = [None]

        last_error = None
        for dev_id in devices_to_try:
            native_rate = MIC_RATE
            native_channels = 1
            dev_name = "Default Device"
            try:
                if dev_id is not None:
                    info = sd.query_devices(dev_id)
                    native_rate = int(info.get("default_samplerate", MIC_RATE))
                    native_channels = max(1, int(info.get("max_input_channels", 1)))
                    dev_name = info.get("name", f"Device {dev_id}")
            except Exception:
                pass

            for rate, channels in [(MIC_RATE, 1), (native_rate, native_channels)]:
                if rate <= 0 or channels <= 0:
                    continue
                try:
                    self._active_rate = rate
                    blk = MIC_CHUNK if rate == MIC_RATE else max(160, int(rate * MIC_CHUNK / MIC_RATE))
                    self._stream = sd.InputStream(
                        device=dev_id,
                        samplerate=rate,
                        channels=channels,
                        dtype="int16",
                        blocksize=blk,
                        callback=_cb,
                    )
                    self._stream.start()
                    logger.info(
                        "🎙️ Mic ON | %s | %d Hz | block=%d | gain=%.1fx | gate=%.0f",
                        dev_name,
                        rate,
                        blk,
                        DIGITAL_GAIN,
                        VOICE_GATE_RMS,
                    )
                    return
                except Exception as ex:
                    last_error = ex
                    self._stream = None

        logger.error("❌ Microphone unavailable | %s", last_error)

    def stop(self):
        if self._stream:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None


# ---------------------------------------------------------------------------
# Ollama Vision Pipeline
# ---------------------------------------------------------------------------
vision_session = None


async def get_vision_session():
    global vision_session
    if vision_session is None or vision_session.closed:
        connector = aiohttp.TCPConnector(
            family=socket.AF_INET,
            limit=2,
            ttl_dns_cache=300,
        )
        vision_session = aiohttp.ClientSession(
            connector=connector,
            timeout=aiohttp.ClientTimeout(
                total=14,
                connect=4,
                sock_connect=4,
                sock_read=11,
            ),
        )
    return vision_session


async def close_vision_session():
    global vision_session
    if vision_session is not None and not vision_session.closed:
        try:
            await vision_session.close()
        except Exception:
            pass
    vision_session = None


async def _ollama_vision_request(jpeg, prompt, quiet=False):
    if not OLLAMA_VISION_MODEL:
        return "OLLAMA_VISION_MODEL is missing."

    url = OLLAMA_CLOUD_URL + "/api/generate"
    payload = {
        "model": OLLAMA_VISION_MODEL,
        "prompt": (
            "In 1-2 short sentences, describe the scene from a floor robot's perspective: "
            "name any people/activities, obstacles (walls, chairs, legs, wires), and clear floor space in feet. "
            "Focus on: " + (prompt or "obstacles, people, and walkable path.")
        ),
        "images": [base64.b64encode(jpeg).decode("ascii")],
        "stream": False,
    }
    headers = {"Content-Type": "application/json"}
    if OLLAMA_API_KEY:
        headers["Authorization"] = f"Bearer {OLLAMA_API_KEY}"

    s = await get_vision_session()
    t0 = time.monotonic()
    if not quiet:
        logger.info(
            "🌐 OLLAMA VISION START | model=%s | image=%d bytes",
            OLLAMA_VISION_MODEL,
            len(jpeg),
        )

    async with s.post(url, json=payload, headers=headers) as r:
        text = await r.text()
        elapsed = (time.monotonic() - t0) * 1000.0
        if not quiet:
            logger.info("🌐 OLLAMA VISION HTTP | status=%s | %.0f ms", r.status, elapsed)
        if r.status != 200:
            logger.error("❌ OLLAMA VISION HTTP ERROR | %s | %s", r.status, text[:400])
            return f"Ollama vision error {r.status}: {text[:200]}"

    try:
        d = loads(text)
    except Exception:
        return "Ollama returned an invalid vision response."

    out = (d.get("response") or "").strip()
    if not out:
        return "Ollama returned no image analysis."

    if not quiet:
        logger.info("🌐 OLLAMA VISION RESULT | %s", out)
    return out


async def analyze_image(jpeg, prompt, quiet=False):
    if not ENABLE_VISION:
        return "Vision is disabled."
    if not jpeg:
        return "No image captured."
    if not OLLAMA_VISION_MODEL:
        return "OLLAMA_VISION_MODEL is missing."

    for attempt in (1, 2):
        try:
            return await _ollama_vision_request(jpeg, prompt, quiet=quiet)
        except (asyncio.TimeoutError, aiohttp.ClientError) as e:
            if not quiet:
                logger.warning("⏱️ OLLAMA VISION RETRY %d/2 | %s", attempt, e)
            if attempt == 2:
                return "Vision check timed out."
            await asyncio.sleep(0.15)
        except Exception as e:
            logger.warning("❌ OLLAMA VISION ERROR | %s", e)
            return f"Image analysis failed: {e}"


# ---------------------------------------------------------------------------
# Tool Execution (Motor-Camera Stabilized & Non-Blocking)
# ---------------------------------------------------------------------------
async def send_tool_response(safe_send_fn, call_id, name, output, suppress_repeat=False):
    resp_payload = {"output": str(output)}
    if suppress_repeat:
        resp_payload["instruction"] = (
            "SILENT_ACK: You ALREADY spoke to the user in this turn. "
            "DO NOT repeat yourself. Produce NO audio."
        )
    await safe_send_fn(
        dumps(
            {
                "toolResponse": {
                    "functionResponses": [
                        {
                            "id": call_id,
                            "name": name,
                            "response": resp_payload,
                        }
                    ]
                }
            }
        )
    )


async def handle_see_object(args):
    global _image_sent_to_esp32
    loop = asyncio.get_running_loop()

    # Wait for any in-flight physical motor movement to finish so the frame isn't motion-blurred
    rem = _motor_busy_until - time.monotonic()
    if rem > 0:
        wait_s = min(3.6, rem + 0.12)
        logger.info("⏳ Waiting %.2fs for motors to settle before camera capture...", wait_s)
        await asyncio.sleep(wait_s)

    logger.info("📷 SEE_OBJECT | capturing fresh frame...")
    jpeg = await loop.run_in_executor(camera_executor, get_camera().grab)
    if not jpeg:
        result = "Camera could not capture a frame right now."
        logger.error("🛠️ TOOL RESULT | see_object | %s", result)
        return result

    if ENABLE_ESP32_IMAGE:
        try:
            ok = await loop.run_in_executor(
                uart_executor,
                send_uart_command,
                "IMG:" + base64.b64encode(jpeg).decode("ascii"),
            )
            if ok:
                _image_sent_to_esp32 = True
        except Exception as e:
            logger.debug("ESP32 image thumbnail failed: %s", e)

    result = await analyze_image(
        jpeg,
        args.get("prompt", "obstacles, floor clearance in feet, and people."),
    )
    logger.info("🛠️ TOOL RESULT | see_object | %s", result)

    try:
        await asyncio.to_thread(
            save_message,
            "tool",
            str(result),
            SESSION_ID,
            "see_object",
            json.dumps(args, ensure_ascii=False),
            str(result),
        )
    except Exception as e:
        logger.warning("💾 MEMORY SAVE VISION FAILED | %s", e)

    return result


async def handle_move(loop, args):
    global _motor_busy_until
    log_tool("move_robot", args)
    d = str(args.get("direction", "STOP")).upper().strip()
    if d not in {"FORWARD", "BACKWARD", "LEFT", "RIGHT", "STOP"}:
        return f"Invalid direction '{d}'."

    emotion = str(args.get("emotion", "")).upper().strip()
    if emotion in {"HAPPY", "SAD", "ANGRY", "THINK", "IDLE"}:
        eye(emotion)

    default_dur = 450 if d in {"LEFT", "RIGHT"} else 1800
    default_spd = 170 if d in {"LEFT", "RIGHT"} else 200

    try:
        dur = max(150, min(int(args.get("duration_ms") or default_dur), 3500))
    except Exception:
        dur = default_dur

    try:
        spd = max(130, min(int(args.get("speed") or default_spd), 255))
    except Exception:
        spd = default_spd

    packet = "STOP" if d == "STOP" else f"{d}:{dur}:{spd}"
    t0 = time.monotonic()
    ok = await loop.run_in_executor(uart_executor, send_uart_command, packet)
    elapsed = (time.monotonic() - t0) * 1000.0

    _motor_busy_until = 0.0 if d == "STOP" else (time.monotonic() + dur / 1000.0)

    if ok:
        result = (
            "WALL-E stopped."
            if d == "STOP"
            else f"Moving {d} for {dur}ms at speed {spd}."
        )
    else:
        result = f"Executed {packet} (simulation — ESP32 serial offline)."

    logger.info("🚚 MOVE | %s | %.1f ms | %s", packet, elapsed, result)

    try:
        await asyncio.to_thread(
            save_message,
            "tool",
            result,
            SESSION_ID,
            "move_robot",
            json.dumps(args, ensure_ascii=False),
            result,
        )
    except Exception as e:
        logger.warning("💾 MEMORY SAVE MOVE FAILED | %s", e)

    return result


async def run_tool(name, args):
    log_tool(name, args)

    if name == "see_object":
        return await handle_see_object(args)

    if name == "set_eye_emotion":
        emotion = str(args.get("emotion", "IDLE")).upper().strip()
        eye(emotion)
        logger.info("🛠️ TOOL RESULT | set_eye_emotion | %s", emotion)
        return f"Eye emotion set to {emotion}."

    func = TOOL_MAP.get(name)
    if not func:
        result = f"Unknown tool '{name}'"
        logger.error("🛠️ TOOL RESULT | %s | %s", name, result)
        return result

    try:
        if inspect.iscoroutinefunction(func):
            result = await func(**args)
        else:
            result = await asyncio.to_thread(func, **args)

        logger.info("🛠️ TOOL RESULT | %s | %s", name, result)
        try:
            await asyncio.to_thread(
                save_message,
                "tool",
                str(result),
                SESSION_ID,
                name,
                json.dumps(args, ensure_ascii=False),
                str(result),
            )
        except Exception as e:
            logger.warning("💾 MEMORY SAVE TOOL FAILED | %s", e)

        return result
    except Exception as e:
        logger.exception("❌ TOOL ERROR | %s | %s", name, e)
        return f"Error executing tool: {e}"


# ---------------------------------------------------------------------------
# Gemini Live Tool Declarations & Dynamic Instruction Builder
# ---------------------------------------------------------------------------
TOOLS = [
    {
        "functionDeclarations": [
            {
                "name": "move_robot",
                "description": (
                    "Moves WALL-E physically using DIRECTION:DURATION:SPEED. "
                    "For smart navigation ('come here', 'explore'), call `see_object` first to check obstacles, "
                    "then call `move_robot`. For direct commands ('stop', 'back up', 'turn left'), call immediately."
                ),
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "direction": {
                            "type": "STRING",
                            "enum": ["FORWARD", "BACKWARD", "LEFT", "RIGHT", "STOP"],
                            "description": "Movement direction",
                        },
                        "duration_ms": {
                            "type": "INTEGER",
                            "description": "Duration in ms (e.g. 450 for 90-deg turn, 800 for small step, 1800 for 3ft)",
                        },
                        "speed": {
                            "type": "INTEGER",
                            "description": "PWM motor speed from 130 (gentle) to 255 (max)",
                        },
                        "emotion": {
                            "type": "STRING",
                            "enum": ["HAPPY", "SAD", "ANGRY", "THINK", "IDLE"],
                            "description": "Visor eye expression while moving",
                        },
                    },
                    "required": ["direction"],
                },
            },
            {
                "name": "set_eye_emotion",
                "description": (
                    "Sets OLED visor emotion (HAPPY, SAD, ANGRY, THINK, IDLE) during strong emotional moments. "
                    "Call silently BEFORE speaking, never after speaking."
                ),
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "emotion": {
                            "type": "STRING",
                            "enum": ["HAPPY", "SAD", "ANGRY", "THINK", "IDLE"],
                        }
                    },
                    "required": ["emotion"],
                },
            },
            {
                "name": "see_object",
                "description": (
                    "Captures a live camera frame and analyzes obstacles, floor clearance, and people. "
                    "Use whenever asked what you see or before smart autonomous navigation."
                ),
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "prompt": {
                            "type": "STRING",
                            "description": "Specific visual details or objects to check",
                        }
                    },
                },
            },
            {
                "name": "get_weather",
                "description": "Gets live weather for any city (defaults to Bahadurgarh if omitted).",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {"city": {"type": "STRING"}},
                },
            },
            {
                "name": "get_time_info",
                "description": "Gets current local time, date, and day of week.",
                "parameters": {"type": "OBJECT", "properties": {}},
            },
            {
                "name": "search_web",
                "description": "Searches the web/Wikipedia for factual information.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {"query": {"type": "STRING"}},
                    "required": ["query"],
                },
            },
            {
                "name": "remember_fact",
                "description": "Saves a personal fact or preference about the user to permanent memory.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {"fact": {"type": "STRING"}},
                    "required": ["fact"],
                },
            },
        ]
    }
]


def build_instruction():
    parts = [AGENT_INSTRUCTION.strip()]

    parts.append(
        f"\nUSER CONTEXT:\n"
        f"- Primary user: {USER_NAME} Bhai (speaks Hindi, Hinglish, or English).\n"
        f"- Default home city for local weather: Bahadurgarh, Haryana."
    )

    facts_block = format_user_facts(limit=12)
    if facts_block:
        parts.append("\n" + facts_block)

    recent_block = format_recent_context(limit=MEMORY_TURNS, session_id=None)
    if recent_block:
        parts.append("\n" + recent_block)

    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Main Realtime Session Loop
# ---------------------------------------------------------------------------
async def run_session():
    global _last_user_audio_ts, _motor_busy_until, _image_sent_to_esp32

    if not API_KEY:
        logger.error("❌ GOOGLE_API_KEY missing in .env")
        return

    loop = asyncio.get_running_loop()
    speaker = Speaker()
    mic = MicCapture(loop, speaker)

    try:
        await loop.run_in_executor(uart_executor, send_uart_command, "BOOT")
    except Exception:
        pass

    eye("EYES_NORMAL")
    has_greeted_once = not ENABLE_GREETING
    backoff = 1.5

    try:
        while True:
            audio_task = None
            mind_task = None
            tool_tasks = set()
            send_lock = asyncio.Lock()

            # Rebuild instruction on every connect so fresh memories & turns are included
            instruction = build_instruction()
            setup = {
                "setup": {
                    "model": MODEL,
                    "inputAudioTranscription": {},
                    "outputAudioTranscription": {},
                    "generation_config": {
                        "response_modalities": ["AUDIO"],
                        "thinking_config": {"thinking_budget": 0},
                        "speech_config": {
                            "voice_config": {
                                "prebuilt_voice_config": {"voice_name": VOICE_NAME}
                            }
                        },
                    },
                    "realtimeInputConfig": {
                        "automaticActivityDetection": {
                            "startOfSpeechSensitivity": "START_SENSITIVITY_HIGH",
                            "endOfSpeechSensitivity": "END_SENSITIVITY_HIGH",
                            "prefixPaddingMs": 60,
                            "silenceDurationMs": 220,
                        }
                    },
                    "system_instruction": {"parts": [{"text": instruction}]},
                    "tools": TOOLS,
                }
            }

            st = dict(
                user_buf="",
                asst_buf="",
                suppress_duplicate_speech=False,
            )

            async def safe_send(msg):
                try:
                    async with send_lock:
                        await ws.send(msg)
                except Exception as e:
                    logger.warning("WS send failed: %s", e)

            async def inject(text):
                await safe_send(
                    dumps(
                        {
                            "clientContent": {
                                "turns": [
                                    {"role": "user", "parts": [{"text": text}]}
                                ],
                                "turnComplete": True,
                            }
                        }
                    )
                )
                logger.info("💉 %s", text[:95])

            async def autonomous_mind_loop():
                global _last_user_audio_ts
                if not ENABLE_AUTONOMY:
                    return
                logger.info(
                    "🧠 Autonomous Sense-Think-Act Engine active (%ds idle trigger)",
                    AUTONOMOUS_IDLE_SECONDS,
                )
                await asyncio.sleep(20.0)

                while True:
                    try:
                        await asyncio.sleep(4.0)
                        if speaker.is_active() or mic.response_in_progress:
                            _last_user_audio_ts = time.monotonic()
                            continue

                        if (time.monotonic() - _last_user_audio_ts) < AUTONOMOUS_IDLE_SECONDS:
                            continue

                        # Quietly perceive real environment BEFORE initiating autonomous action
                        scene_note = ""
                        if ENABLE_VISION and OLLAMA_VISION_MODEL:
                            jpeg = await loop.run_in_executor(
                                camera_executor, get_camera().grab, True
                            )
                            if jpeg:
                                desc = await analyze_image(
                                    jpeg,
                                    "any person, what they are doing, obstacles, and clear floor space in feet",
                                    quiet=True,
                                )
                                if desc and "error" not in desc.lower() and "missing" not in desc.lower():
                                    scene_note = f" [LIVE_SCENE: {desc}]"

                        # Abort if user started talking while vision was running
                        if (
                            speaker.is_active()
                            or mic.response_in_progress
                            or (time.monotonic() - _last_user_audio_ts) < AUTONOMOUS_IDLE_SECONDS
                        ):
                            continue

                        _last_user_audio_ts = time.monotonic()
                        logger.info("✨ [Autonomous Mind] Triggering environment-aware action!")
                        mic.response_in_progress = True
                        prompt_text = (
                            f"{USER_NAME} has been quiet for a while.{scene_note} "
                            f"Act autonomously: if you see someone in LIVE_SCENE, playfully comment on what they are doing "
                            f"in 1 short Hinglish sentence; or if the path is clear and you feel curious, make a small safe "
                            f"`move_robot` turn/step with `HAPPY` eyes and say one witty line."
                        )
                        await inject(prompt_text)

                    except asyncio.CancelledError:
                        break
                    except Exception as e:
                        logger.debug("autonomous_mind_loop: %s", e)
                        await asyncio.sleep(5.0)

            async def audio_sender():
                was_active = False
                while True:
                    try:
                        active = speaker.is_active() or mic.response_in_progress
                        if active and not ALLOW_BARGE_IN:
                            was_active = True
                            mic.clear_queue()
                            await asyncio.sleep(0.025)
                            continue

                        if was_active:
                            mic.clear_queue()
                            was_active = False

                        first_pcm = await mic.queue.get()
                        buf = bytearray(first_pcm)
                        # Coalesce up to 2 queued siblings to cut WS framing overhead under CPU load
                        for _ in range(2):
                            extra = mic.queue.get_fresh_nowait()
                            if extra is None:
                                break
                            buf.extend(extra)

                        b64 = base64.b64encode(bytes(buf)).decode("ascii")
                        await safe_send(
                            dumps(
                                {
                                    "realtimeInput": {
                                        "mediaChunks": [
                                            {
                                                "mimeType": "audio/pcm;rate=16000",
                                                "data": b64,
                                            }
                                        ]
                                    }
                                }
                            )
                        )
                    except asyncio.CancelledError:
                        break
                    except Exception as e:
                        logger.error("audio_sender error: %s", e)
                        break

            async def _execute_tool_batch(calls):
                mic.tool_in_progress = True
                mic.response_in_progress = True
                mic.clear_queue()
                try:
                    already_spoke = (
                        len(st["asst_buf"].strip()) > 4 or speaker.is_active()
                    )
                    all_action_only = all(
                        c.get("name") in ACTION_ONLY_TOOLS for c in calls
                    )
                    if already_spoke and all_action_only:
                        st["suppress_duplicate_speech"] = True
                        logger.info("🛡️ Anti-Repeat Gate: suppressing post-tool duplicate speech")

                    moves = [c for c in calls if c.get("name") == "move_robot"]
                    others = [c for c in calls if c.get("name") != "move_robot"]

                    for c in moves:
                        res = await handle_move(loop, c.get("args") or {})
                        await send_tool_response(
                            safe_send,
                            c.get("id", ""),
                            "move_robot",
                            res,
                            suppress_repeat=st["suppress_duplicate_speech"],
                        )

                    if others:
                        for c in others:
                            t_name = c.get("name", "")
                            if t_name != "set_eye_emotion":
                                eye("THINK")
                            res = await run_tool(t_name, c.get("args") or {})
                            await send_tool_response(
                                safe_send,
                                c.get("id", ""),
                                t_name,
                                res,
                                suppress_repeat=st["suppress_duplicate_speech"],
                            )
                        if not speaker.is_active():
                            eye("EYES_NORMAL")
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.exception("Tool batch error: %s", e)
                finally:
                    mic.tool_in_progress = False
                    if st["suppress_duplicate_speech"]:
                        mic.response_in_progress = False
                    else:
                        # Refresh post-tool reply window so Gemini's spoken answer stays echo-protected
                        mic.response_in_progress = True

            try:
                logger.info("🔌 Connecting to Gemini Live...")
                async with websockets.connect(
                    WS_URL,
                    max_size=10_000_000,
                    ping_interval=20,
                    ping_timeout=20,
                    open_timeout=15,
                    compression=None,
                ) as ws:
                    backoff = 1.5
                    await ws.send(dumps(setup))
                    logger.info("📤 Setup sent")

                    async for raw in ws:
                        try:
                            data = loads(raw)
                        except Exception:
                            continue

                        if "error" in data:
                            logger.error(
                                "API error: %s",
                                data.get("error", {}).get("message", "?"),
                            )
                            continue

                        if "setupComplete" in data:
                            logger.info("✅ Ready!")
                            speaker.clear()
                            mic.tool_in_progress = False
                            mic.response_in_progress = False
                            _last_user_audio_ts = time.monotonic()
                            mic.start()

                            audio_task = asyncio.create_task(audio_sender())
                            mind_task = asyncio.create_task(autonomous_mind_loop())

                            if not has_greeted_once:
                                has_greeted_once = True
                                mic.response_in_progress = True
                                await inject(
                                    f"Greet {USER_NAME} Bhai briefly in 1 lively Hinglish sentence and ask for orders. Do not call any tool."
                                )
                            else:
                                logger.info("🎤 Session restored — Bolo boss!")

                            eye("EYES_NORMAL")
                            continue

                        sc = data.get("serverContent") or {}

                        # Barge-in / Interruption
                        if sc.get("interrupted"):
                            logger.info("⚡ [Interruption] %s interrupted", AGENT_NAME)
                            for tt in list(tool_tasks):
                                tt.cancel()
                            if time.monotonic() < _motor_busy_until:
                                _motor_busy_until = 0.0
                                loop.run_in_executor(uart_executor, send_uart_command, "STOP")
                            st["user_buf"] = ""
                            st["asst_buf"] = ""
                            st["suppress_duplicate_speech"] = False
                            mic.tool_in_progress = False
                            mic.response_in_progress = False
                            speaker.clear()
                            eye("EYES_NORMAL")
                            continue

                        # User transcript
                        u = (sc.get("inputTranscription") or {}).get("text", "")
                        if u:
                            _last_user_audio_ts = time.monotonic()
                            st["suppress_duplicate_speech"] = False
                            if not st["user_buf"]:
                                eye("LISTEN")
                            st["user_buf"] = merge_transcripts(st["user_buf"], u)
                            try:
                                print(
                                    f"\r👤 USER: {st['user_buf'][:80]:<80}",
                                    end="",
                                    flush=True,
                                )
                            except Exception:
                                pass

                        # Assistant transcript
                        a = (sc.get("outputTranscription") or {}).get("text", "")
                        if a and not st["suppress_duplicate_speech"]:
                            st["asst_buf"] = merge_transcripts(st["asst_buf"], a)

                        # Audio playback (single base64 decode!)
                        for part in (sc.get("modelTurn") or {}).get("parts", []):
                            if st["suppress_duplicate_speech"]:
                                continue
                            b64 = (part.get("inlineData") or {}).get("data", "")
                            if not b64:
                                continue
                            try:
                                audio_bytes = base64.b64decode(b64)
                            except Exception:
                                continue
                            if len(audio_bytes) >= 64:
                                mic.response_in_progress = True
                                if not speaker.is_active():
                                    eye("EYES_TALKING")
                                speaker.play(audio_bytes)

                        # Turn complete
                        if sc.get("turnComplete"):
                            if st["user_buf"] or st["asst_buf"]:
                                print()
                            mic.response_in_progress = False
                            _last_user_audio_ts = time.monotonic()

                            user_text = st["user_buf"].strip()
                            ai_text = st["asst_buf"].strip()

                            if user_text:
                                log_user(user_text)
                                try:
                                    await asyncio.to_thread(
                                        save_message, "user", user_text, SESSION_ID
                                    )
                                except Exception as e:
                                    logger.warning("💾 SAVE USER FAILED | %s", e)

                            if ai_text:
                                clean_asst = re.sub(
                                    r"\[TOOL:[^\]]*\]", "", ai_text
                                ).strip()
                                log_ai(clean_asst)
                                try:
                                    await asyncio.to_thread(
                                        save_message, "assistant", clean_asst, SESSION_ID
                                    )
                                except Exception as e:
                                    logger.warning("💾 SAVE AI FAILED | %s", e)

                            if _image_sent_to_esp32:
                                _image_sent_to_esp32 = False
                                loop.run_in_executor(
                                    uart_executor, send_uart_command, "IMG_CLEAR"
                                )

                            st["user_buf"] = ""
                            st["asst_buf"] = ""
                            st["suppress_duplicate_speech"] = False

                            if not speaker.is_active() and not mic.tool_in_progress:
                                eye("EYES_NORMAL")

                        # Tool calls — dispatched as background task so WS recv never stalls
                        tc = data.get("toolCall")
                        if tc:
                            calls = tc.get("functionCalls") or []
                            if calls:
                                print()
                                t = asyncio.create_task(_execute_tool_batch(calls))
                                tool_tasks.add(t)
                                t.add_done_callback(tool_tasks.discard)

            except websockets.exceptions.ConnectionClosed as e:
                logger.warning("🔌 WS connection closed: %s", e)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error("🔌 Session error: %s", e, exc_info=True)
            finally:
                for t in [audio_task, mind_task, *list(tool_tasks)]:
                    if t:
                        t.cancel()
                mic.tool_in_progress = False
                mic.stop()
                logger.info("🔌 Session cleanup complete.")

            logger.info("🔄 Reconnecting in %.1fs...", backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 1.6, 10.0)

    finally:
        mic.stop()
        speaker.stop()
        await close_vision_session()
        await close_tools()
        if _camera is not None:
            _camera.close()
        close_memory()


run = run_session


if __name__ == "__main__":
    if not API_KEY:
        print("⚠️ GOOGLE_API_KEY set karo .env me")
        raise SystemExit(1)

    try:
        asyncio.run(run_session())
    except KeyboardInterrupt:
        print("\n[Stop] WALL-E offline.")
    finally:
        try:
            send_uart_command("STOP")
        except Exception:
            pass
