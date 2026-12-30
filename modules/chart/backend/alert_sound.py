"""Local alert audio engine: built-in & custom PCM WAV library + native platform playback.

Plays alert sounds directly from Chart's Python backend so alerts work even when TALYX is
minimized to the tray or no Chart panel is open. Uses only the Python standard library
(``wave``, ``array``, ``ctypes`` against Windows ``winmm.dll``, and ``/usr/bin/afplay`` on
macOS), with zero extra dependencies.
"""
from __future__ import annotations

import array
import ctypes
import io
import json
import logging
import math
import queue
import subprocess
import sys
import tempfile
import threading
import uuid
import wave
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from talyx_sdk import ContractError
from talyx_sdk.atomic import write_text_atomic
from talyx_sdk.i18n import t

LOG = logging.getLogger(__name__)

BUILTIN_SOUNDS_DIR = Path(__file__).parent / "sounds"
DEFAULT_SOUND_ID = "default"
DEFAULT_VOLUME = 80
DEFAULT_DURATION = 0

MAX_SOUND_BYTES = 5 * 1024 * 1024
MAX_SOUND_DURATION_S = 60.0
MIN_SAMPLE_RATE = 8_000
MAX_SAMPLE_RATE = 96_000
MAX_CUSTOM_SOUNDS = 50
LOOP_GAP_SECONDS = 0.12

BUILTIN_SOUNDS: tuple[dict[str, str], ...] = (
    {"id": "default", "name": "Default", "file": "default.wav"},
    {"id": "chime", "name": "Chime", "file": "chime.wav"},
    {"id": "bell", "name": "Bell", "file": "bell.wav"},
    {"id": "pulse", "name": "Pulse", "file": "pulse.wav"},
    {"id": "ping", "name": "Ping", "file": "ping.wav"},
)
BUILTIN_BY_ID = {item["id"]: item for item in BUILTIN_SOUNDS}


@dataclass(frozen=True)
class PcmWave:
    """Normalized 16-bit signed little-endian PCM wave."""
    sample_rate: int
    channels: int
    frames: bytes
    sample_width: int = 2

    @property
    def duration_s(self) -> float:
        denom = self.sample_rate * self.channels * self.sample_width
        return len(self.frames) / denom if denom else 0.0


def _to_pcm16(raw: bytes, sample_width: int) -> bytes:
    """Convert 8/16/24/32-bit PCM frames to signed 16-bit little-endian PCM."""
    if sample_width == 2:
        return raw
    out = array.array("h")
    if sample_width == 1:
        # 8-bit WAV PCM is unsigned [0..255] centered at 128.
        out.extend((b - 128) << 8 for b in raw)
    elif sample_width == 3:
        # 24-bit signed little-endian: take top 16 bits (bytes 1 and 2).
        for idx in range(0, len(raw) - 2, 3):
            sample = int.from_bytes(raw[idx + 1:idx + 3], "little", signed=True)
            out.append(sample)
    elif sample_width == 4:
        # 32-bit signed little-endian: take top 16 bits (bytes 2 and 3).
        for idx in range(0, len(raw) - 3, 4):
            sample = int.from_bytes(raw[idx + 2:idx + 4], "little", signed=True)
            out.append(sample)
    else:
        raise ContractError("invalid_input", t("Unsupported WAV sample width"))
    if sys.byteorder != "little":
        out.byteswap()
    return out.tobytes()


def decode_wav_bytes(data: bytes) -> PcmWave:
    """Validate and decode an uncompressed PCM WAV byte payload into normalized 16-bit PCM."""
    if not data:
        raise ContractError("invalid_input", t("Audio file is empty"))
    if len(data) > MAX_SOUND_BYTES:
        raise ContractError("invalid_input", t("Audio file is too large (max 5 MB)"))
    try:
        with wave.open(io.BytesIO(data), "rb") as reader:
            if reader.getcomptype() != "NONE":
                raise ContractError("invalid_input", t("Only uncompressed PCM WAV audio is supported"))
            channels = reader.getnchannels()
            sample_width = reader.getsampwidth()
            sample_rate = reader.getframerate()
            frame_count = reader.getnframes()
            if channels not in (1, 2):
                raise ContractError("invalid_input", t("Audio must be mono or stereo"))
            if sample_width not in (1, 2, 3, 4):
                raise ContractError("invalid_input", t("Unsupported WAV sample width"))
            if not (MIN_SAMPLE_RATE <= sample_rate <= MAX_SAMPLE_RATE):
                raise ContractError("invalid_input", t("Audio sample rate must be between 8000 and 96000 Hz"))
            if frame_count <= 0:
                raise ContractError("invalid_input", t("Audio file contains no samples"))
            duration = frame_count / sample_rate
            if duration > MAX_SOUND_DURATION_S:
                raise ContractError("invalid_input", t("Audio clip must be 60 seconds or shorter"))
            raw = reader.readframes(frame_count)
    except ContractError:
        raise
    except (wave.Error, EOFError, ValueError) as exc:
        raise ContractError("invalid_input", t("Invalid WAV audio file: {reason}", reason=str(exc))) from exc
    if not raw:
        raise ContractError("invalid_input", t("Audio file contains no samples"))
    align = channels * sample_width
    if len(raw) % align:
        raw = raw[: len(raw) - (len(raw) % align)]
    if not raw:
        raise ContractError("invalid_input", t("Audio file contains no samples"))
    frames = _to_pcm16(raw, sample_width)
    return PcmWave(sample_rate=sample_rate, channels=channels, frames=frames, sample_width=2)


def read_wav_file(path: Path) -> PcmWave:
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise ContractError("not_found", t("Sound file could not be read: {reason}", reason=str(exc))) from exc
    return decode_wav_bytes(data)


def encode_wav_bytes(pcm: PcmWave) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as writer:
        writer.setnchannels(pcm.channels)
        writer.setsampwidth(2)
        writer.setframerate(pcm.sample_rate)
        writer.writeframes(pcm.frames)
    return buf.getvalue()


def scale_pcm16(frames: bytes, volume: float) -> bytes:
    """Scale 16-bit signed LE PCM frames by ``volume`` in [0.0, 1.0]."""
    gain = max(0.0, min(1.0, float(volume)))
    if gain <= 0.0:
        return bytes(len(frames))
    if gain >= 1.0:
        return frames
    samples = array.array("h")
    samples.frombytes(frames)
    if sys.byteorder != "little":
        samples.byteswap()
    for i, sample in enumerate(samples):
        scaled = int(round(sample * gain))
        if scaled > 32767:
            scaled = 32767
        elif scaled < -32768:
            scaled = -32768
        samples[i] = scaled
    if sys.byteorder != "little":
        samples.byteswap()
    return samples.tobytes()


def render_pcm(pcm: PcmWave, *, volume: float = 0.8, duration: float = 0.0) -> bytes:
    """Produce final 16-bit PCM frames with exact duration (0 = once, >0 = loop/trim) and volume scaling."""
    gain = max(0.0, min(1.0, float(volume)))
    secs = max(0.0, min(MAX_SOUND_DURATION_S, float(duration)))
    if secs <= 0.0:
        return scale_pcm16(pcm.frames, gain)
    frame_bytes = pcm.channels * 2
    target_frames = max(1, round(secs * pcm.sample_rate))
    target_bytes = target_frames * frame_bytes
    if gain <= 0.0:
        return bytes(target_bytes)
    # Scale the base clip once BEFORE repeating/tiling so 60s loops stay O(len(unit)) instead of O(60s).
    src = scale_pcm16(pcm.frames[:target_bytes] if len(pcm.frames) >= target_bytes else pcm.frames, gain)
    if len(src) >= target_bytes:
        raw = bytearray(src[:target_bytes])
    else:
        gap_frames = max(0, round(LOOP_GAP_SECONDS * pcm.sample_rate))
        gap = bytes(gap_frames * frame_bytes)
        unit = src + gap
        repeats = (target_bytes + len(unit) - 1) // len(unit)
        raw = bytearray((unit * repeats)[:target_bytes])
    # Tiny 8ms fade-out at tail to prevent click if trimmed mid-cycle (operates only on tail slice).
    fade_frames = min(target_frames, max(1, round(0.008 * pcm.sample_rate)))
    if fade_frames > 1 and target_frames > fade_frames:
        fade_bytes = fade_frames * frame_bytes
        tail_start = target_bytes - fade_bytes
        samples = array.array("h")
        samples.frombytes(raw[tail_start:])
        if sys.byteorder != "little":
            samples.byteswap()
        for f in range(fade_frames):
            factor = (fade_frames - 1 - f) / (fade_frames - 1)
            base = f * pcm.channels
            for ch in range(pcm.channels):
                samples[base + ch] = int(round(samples[base + ch] * factor))
        if sys.byteorder != "little":
            samples.byteswap()
        raw[tail_start:] = samples.tobytes()
    return bytes(raw)


class SoundLibrary:
    """Built-in sounds shipped with Chart plus user-uploaded custom WAVs under userDir."""

    def __init__(self, user_dir: Path, builtin_dir: Path = BUILTIN_SOUNDS_DIR):
        self.user_dir = user_dir
        self.builtin_dir = builtin_dir
        self._index_path = user_dir / "index.json"
        self._lock = threading.Lock()
        self._durations: dict[str, float] = {}

    def _read_index(self) -> list[dict]:
        if not self._index_path.is_file():
            return []
        try:
            data = json.loads(self._index_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if not isinstance(data, list):
            return []
        return [item for item in data if isinstance(item, dict) and isinstance(item.get("id"), str)
                and isinstance(item.get("file"), str)]

    def _write_index(self, items: list[dict]) -> None:
        self.user_dir.mkdir(parents=True, exist_ok=True)
        write_text_atomic(self._index_path, json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")

    def _duration_of(self, key: str, path: Path) -> float:
        cached = self._durations.get(key)
        if cached is not None:
            return cached
        try:
            with wave.open(str(path), "rb") as reader:
                rate = reader.getframerate()
                dur = round(reader.getnframes() / rate, 2) if rate else 0.0
        except (OSError, wave.Error):
            dur = 0.0
        self._durations[key] = dur
        return dur

    def list(self) -> list[dict]:
        with self._lock:
            items: list[dict] = []
            for entry in BUILTIN_SOUNDS:
                path = self.builtin_dir / entry["file"]
                items.append({
                    "id": entry["id"],
                    "name": entry["name"],
                    "builtin": True,
                    "duration": self._duration_of(entry["id"], path),
                })
            for entry in self._read_index():
                path = self.user_dir / entry["file"]
                if not path.is_file():
                    continue
                items.append({
                    "id": entry["id"],
                    "name": entry.get("name") or entry["id"],
                    "builtin": False,
                    "duration": round(float(entry.get("duration") or self._duration_of(entry["id"], path)), 2),
                })
            return items

    def resolve(self, sound_id: str | None, *, fallback_default: bool = True) -> Path:
        key = sound_id or DEFAULT_SOUND_ID
        if key in BUILTIN_BY_ID:
            return self.builtin_dir / BUILTIN_BY_ID[key]["file"]
        with self._lock:
            for entry in self._read_index():
                if entry["id"] == key:
                    path = (self.user_dir / entry["file"]).resolve()
                    if path.is_relative_to(self.user_dir.resolve()) and path.is_file():
                        return path
                    break
        if fallback_default:
            return self.builtin_dir / BUILTIN_BY_ID[DEFAULT_SOUND_ID]["file"]
        raise ContractError("not_found", t("Sound {sound_id} was not found", sound_id=key))

    def upload(self, name: str, wav_bytes: bytes) -> dict:
        clean_name = name.strip()
        if not clean_name or len(clean_name) > 80:
            raise ContractError("invalid_input", t("Enter a sound name (1 to 80 characters)"))
        pcm = decode_wav_bytes(wav_bytes)
        canonical = encode_wav_bytes(pcm)
        with self._lock:
            items = [item for item in self._read_index() if (self.user_dir / item["file"]).is_file()]
            if len(items) >= MAX_CUSTOM_SOUNDS:
                raise ContractError("invalid_input", t("You can store at most {limit} custom alert sounds", limit=MAX_CUSTOM_SOUNDS))
            uid = uuid.uuid4().hex[:12]
            sound_id = f"custom:{uid}"
            filename = f"{uid}.wav"
            self.user_dir.mkdir(parents=True, exist_ok=True)
            target = self.user_dir / filename
            tmp = target.with_suffix(".wav.tmp")
            tmp.write_bytes(canonical)
            tmp.replace(target)
            duration = round(pcm.duration_s, 2)
            record = {"id": sound_id, "name": clean_name, "file": filename, "duration": duration}
            items.append(record)
            self._write_index(items)
            self._durations[sound_id] = duration
            return {"id": sound_id, "name": clean_name, "builtin": False, "duration": duration}

    def delete(self, sound_id: str) -> None:
        if sound_id in BUILTIN_BY_ID:
            raise ContractError("invalid_input", t("Built-in alert sounds cannot be deleted"))
        with self._lock:
            items = self._read_index()
            found = next((item for item in items if item["id"] == sound_id), None)
            if found is None:
                raise ContractError("not_found", t("Sound {sound_id} was not found", sound_id=sound_id))
            path = (self.user_dir / found["file"]).resolve()
            if path.is_relative_to(self.user_dir.resolve()):
                try:
                    path.unlink(missing_ok=True)
                except OSError as exc:
                    LOG.warning("Could not remove sound file %s: %s", path, exc)
            remaining = [item for item in items if item["id"] != sound_id]
            self._write_index(remaining)
            self._durations.pop(sound_id, None)


# ── Windows winmm.dll waveOut driver ─────────────────────────────────────────

WAVE_FORMAT_PCM = 1
WAVE_MAPPER = 0xFFFFFFFF
CALLBACK_EVENT = 0x00050000
WHDR_DONE = 0x00000001
WAIT_OBJECT_0 = 0x00000000


class _WAVEFORMATEX(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("wFormatTag", ctypes.c_uint16),
        ("nChannels", ctypes.c_uint16),
        ("nSamplesPerSec", ctypes.c_uint32),
        ("nAvgBytesPerSec", ctypes.c_uint32),
        ("nBlockAlign", ctypes.c_uint16),
        ("wBitsPerSample", ctypes.c_uint16),
        ("cbSize", ctypes.c_uint16),
    ]


class _WAVEHDR(ctypes.Structure):
    _fields_ = [
        ("lpData", ctypes.c_char_p),
        ("dwBufferLength", ctypes.c_uint32),
        ("dwBytesRecorded", ctypes.c_uint32),
        ("dwUser", ctypes.c_size_t),
        ("dwFlags", ctypes.c_uint32),
        ("dwLoops", ctypes.c_uint32),
        ("lpNext", ctypes.c_void_p),
        ("reserved", ctypes.c_size_t),
    ]


_winmm_ready = False
_winmm = None
_kernel32 = None


def _load_winmm():
    global _winmm_ready, _winmm, _kernel32
    if _winmm_ready:
        return _winmm, _kernel32
    _winmm_ready = True
    if sys.platform != "win32":
        return None, None
    try:
        winmm = ctypes.WinDLL("winmm")
        kernel32 = ctypes.WinDLL("kernel32")

        winmm.waveOutOpen.argtypes = [
            ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint32, ctypes.POINTER(_WAVEFORMATEX),
            ctypes.c_size_t, ctypes.c_size_t, ctypes.c_uint32,
        ]
        winmm.waveOutOpen.restype = ctypes.c_uint32
        winmm.waveOutPrepareHeader.argtypes = [ctypes.c_void_p, ctypes.POINTER(_WAVEHDR), ctypes.c_uint32]
        winmm.waveOutPrepareHeader.restype = ctypes.c_uint32
        winmm.waveOutWrite.argtypes = [ctypes.c_void_p, ctypes.POINTER(_WAVEHDR), ctypes.c_uint32]
        winmm.waveOutWrite.restype = ctypes.c_uint32
        winmm.waveOutReset.argtypes = [ctypes.c_void_p]
        winmm.waveOutReset.restype = ctypes.c_uint32
        winmm.waveOutUnprepareHeader.argtypes = [ctypes.c_void_p, ctypes.POINTER(_WAVEHDR), ctypes.c_uint32]
        winmm.waveOutUnprepareHeader.restype = ctypes.c_uint32
        winmm.waveOutClose.argtypes = [ctypes.c_void_p]
        winmm.waveOutClose.restype = ctypes.c_uint32

        kernel32.CreateEventW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_wchar_p]
        kernel32.CreateEventW.restype = ctypes.c_void_p
        kernel32.ResetEvent.argtypes = [ctypes.c_void_p]
        kernel32.ResetEvent.restype = ctypes.c_int
        kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel32.WaitForSingleObject.restype = ctypes.c_uint32
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int

        _winmm, _kernel32 = winmm, kernel32
    except OSError as exc:
        LOG.warning("winmm audio backend unavailable: %s", exc)
    return _winmm, _kernel32


def winmm_play(pcm: PcmWave, frames: bytes, stop_event: threading.Event) -> None:
    """Play 16-bit PCM frames via Windows waveOut*, aborting within ~15 ms when ``stop_event`` is set."""
    if not frames or stop_event.is_set():
        return
    winmm, kernel32 = _load_winmm()
    if winmm is None or kernel32 is None:
        return
    done_event = kernel32.CreateEventW(None, 0, 0, None)
    if not done_event:
        raise OSError("CreateEventW failed for waveOut")
    hwo = ctypes.c_void_p()
    opened = False
    prepared = False
    try:
        block_align = pcm.channels * 2
        wfx = _WAVEFORMATEX(
            wFormatTag=WAVE_FORMAT_PCM,
            nChannels=pcm.channels,
            nSamplesPerSec=pcm.sample_rate,
            nAvgBytesPerSec=pcm.sample_rate * block_align,
            nBlockAlign=block_align,
            wBitsPerSample=16,
            cbSize=0,
        )
        res = winmm.waveOutOpen(ctypes.byref(hwo), WAVE_MAPPER, ctypes.byref(wfx),
                                ctypes.c_size_t(done_event), 0, CALLBACK_EVENT)
        if res != 0:
            raise OSError(f"waveOutOpen failed with code {res}")
        opened = True
        buf = ctypes.create_string_buffer(frames, len(frames))
        hdr = _WAVEHDR(lpData=ctypes.cast(buf, ctypes.c_char_p), dwBufferLength=len(frames))
        res = winmm.waveOutPrepareHeader(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr))
        if res != 0:
            raise OSError(f"waveOutPrepareHeader failed with code {res}")
        prepared = True
        kernel32.ResetEvent(done_event)
        res = winmm.waveOutWrite(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr))
        if res != 0:
            raise OSError(f"waveOutWrite failed with code {res}")
        while not (hdr.dwFlags & WHDR_DONE):
            if stop_event.is_set():
                winmm.waveOutReset(hwo)
                break
            wait = kernel32.WaitForSingleObject(done_event, 15)
            if wait == WAIT_OBJECT_0 and (hdr.dwFlags & WHDR_DONE):
                break
    finally:
        if opened:
            if prepared:
                if not (hdr.dwFlags & WHDR_DONE):
                    winmm.waveOutReset(hwo)
                winmm.waveOutUnprepareHeader(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr))
            winmm.waveOutClose(hwo)
        kernel32.CloseHandle(done_event)


Driver = Callable[[PcmWave, bytes, threading.Event], None]

# ── macOS /usr/bin/afplay driver ──────────────────────────────────────────────

AFPLAY_PATH = "/usr/bin/afplay"
_AFPLAY_POLL_S = 0.01
_AFPLAY_WAIT_S = 0.1


def _afplay_command(wav_path: Path) -> list[str]:
    return [AFPLAY_PATH, str(wav_path)]


def afplay_play(
    pcm: PcmWave,
    frames: bytes,
    stop_event: threading.Event,
    *,
    command_builder: Callable[[Path], Sequence[str]] = _afplay_command,
    temp_dir: Path | None = None,
) -> None:
    """Play 16-bit PCM frames via macOS ``/usr/bin/afplay`` from a short-lived temp WAV.

    Immediately terminates playback (< 20 ms) when ``stop_event`` is set and always
    removes the temporary WAV file on exit.
    """
    if not frames or stop_event.is_set():
        return
    wav_payload = encode_wav_bytes(
        PcmWave(sample_rate=pcm.sample_rate, channels=pcm.channels, frames=frames, sample_width=2)
    )
    tmp_path: Path | None = None
    proc: subprocess.Popen[bytes] | None = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix="talyx-alert-",
            suffix=".wav",
            dir=str(temp_dir) if temp_dir is not None else None,
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(wav_payload)
        if stop_event.is_set():
            return
        proc = subprocess.Popen(
            list(command_builder(tmp_path)),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        while proc.poll() is None:
            if stop_event.wait(timeout=_AFPLAY_POLL_S):
                break
        if proc.returncode not in (0, None) and not stop_event.is_set():
            raise OSError(f"afplay exited with code {proc.returncode}")
    finally:
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=_AFPLAY_WAIT_S)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=_AFPLAY_WAIT_S)
            except (subprocess.TimeoutExpired, OSError) as exc:
                LOG.warning("Could not terminate alert sound process: %s", exc)
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError as exc:
                LOG.warning("Could not remove temp alert WAV %s: %s", tmp_path, exc)


def default_driver() -> Driver:
    """Select the native local audio driver for the current platform."""
    if sys.platform == "darwin":
        return afplay_play
    return winmm_play


@dataclass
class _PlayRequest:
    generation: int
    path: Path
    volume: float
    duration: float


class SoundPlayer:
    """Dedicated background audio worker with immediate preemption, stop(), and fast close()."""

    def __init__(self, library: SoundLibrary, *, driver: Driver | None = None):
        self.library = library
        self._driver = driver if driver is not None else default_driver()
        self._lock = threading.Lock()
        self._generation = 0
        self._stop_event = threading.Event()
        self._queue: queue.SimpleQueue[_PlayRequest | None] = queue.SimpleQueue()
        self._closed = False
        self._thread: threading.Thread | None = None

    def _ensure_worker(self) -> None:
        if self._thread is None and not self._closed:
            self._thread = threading.Thread(target=self._run, name="chart-alert-sound", daemon=True)
            self._thread.start()

    def play(self, sound_id: str | None = None, *, volume: float = DEFAULT_VOLUME / 100.0,
             duration: float = DEFAULT_DURATION, fallback_default: bool = True) -> None:
        """Start playing immediately (non-blocking), preempting any sound currently playing.
        ``volume`` is a linear gain in ``0.0..1.0``; ``duration`` is seconds (``0`` = play once)."""
        path = self.library.resolve(sound_id, fallback_default=fallback_default)
        vol = max(0.0, min(1.0, float(volume)))
        dur = max(0.0, float(duration))
        with self._lock:
            if self._closed:
                return
            self._generation += 1
            gen = self._generation
            self._stop_event.set()
            self._ensure_worker()
            self._queue.put(_PlayRequest(gen, path, vol, dur))

    def stop(self) -> None:
        """Immediately silence any currently playing sound."""
        with self._lock:
            self._generation += 1
            self._stop_event.set()

    def close(self, timeout: float = 0.25) -> None:
        """Abort playback immediately and stop the worker thread within ``timeout`` seconds."""
        with self._lock:
            self._closed = True
            self._generation += 1
            self._stop_event.set()
            thread = self._thread
            if thread is not None:
                self._queue.put(None)
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)

    def _run(self) -> None:
        while True:
            req = self._queue.get()
            if req is None:
                return
            # Coalesce rapid triggers: skip any request superseded by a newer play() or stop().
            with self._lock:
                if self._closed or req.generation != self._generation:
                    continue
                stop_event = threading.Event()
                self._stop_event = stop_event
            try:
                pcm = read_wav_file(req.path)
                frames = render_pcm(pcm, volume=req.volume, duration=req.duration)
                if stop_event.is_set():
                    continue
                self._driver(pcm, frames, stop_event)
            except Exception as exc:  # noqa: BLE001 -- audio device errors must never kill worker thread
                LOG.warning("Alert sound playback failed (%s): %s", req.path.name, exc)


def synthesize_builtin_sounds(target_dir: Path = BUILTIN_SOUNDS_DIR) -> None:
    """Generate the 5 compact, clean synthesized 16-bit 22050Hz mono PCM WAV built-in alert tones."""
    rate = 22_050
    target_dir.mkdir(parents=True, exist_ok=True)

    def make_tone(duration_s: float, sample_fn: Callable[[float], float]) -> bytes:
        n = int(rate * duration_s)
        samples = array.array("h")
        for i in range(n):
            t_s = i / rate
            val = max(-0.95, min(0.95, sample_fn(t_s)))
            samples.append(int(round(val * 32767)))
        if sys.byteorder != "little":
            samples.byteswap()
        return encode_wav_bytes(PcmWave(sample_rate=rate, channels=1, frames=samples.tobytes()))

    def env(t_s: float, start: float, dur: float, attack: float = 0.008, decay: float = 6.0) -> float:
        rel = t_s - start
        if rel < 0.0 or rel > dur:
            return 0.0
        a = min(1.0, rel / attack) if attack > 0 else 1.0
        fade_end = min(1.0, (dur - rel) / 0.015)
        return a * fade_end * math.exp(-decay * rel)

    # 1. default: clean two-note ascending chime (A5 880 Hz -> E6 1318.5 Hz)
    def default_fn(t_s: float) -> float:
        s1 = env(t_s, 0.0, 0.30, decay=7.5) * (0.65 * math.sin(2 * math.pi * 880.0 * t_s)
                                              + 0.2 * math.sin(2 * math.pi * 1760.0 * t_s))
        s2 = env(t_s, 0.14, 0.42, decay=6.0) * (0.7 * math.sin(2 * math.pi * 1318.5 * (t_s - 0.14))
                                               + 0.18 * math.sin(2 * math.pi * 2637.0 * (t_s - 0.14)))
        return (s1 + s2) * 0.8

    # 2. chime: warm major arpeggio (C5 -> E5 -> G5 -> C6)
    def chime_fn(t_s: float) -> float:
        notes = ((0.0, 523.25), (0.09, 659.25), (0.18, 783.99), (0.27, 1046.50))
        total = 0.0
        for start, freq in notes:
            rel = t_s - start
            total += env(t_s, start, 0.45, decay=5.5) * (
                0.55 * math.sin(2 * math.pi * freq * rel) + 0.15 * math.sin(2 * math.pi * freq * 2 * rel)
            )
        return total * 0.7

    # 3. bell: metallic bell with soft harmonic overtones (F#5 740 Hz)
    def bell_fn(t_s: float) -> float:
        partials = ((1.0, 0.65, 4.0), (2.0, 0.25, 6.5), (2.76, 0.15, 9.0), (4.07, 0.08, 12.0))
        base = 739.99
        return sum(
            env(t_s, 0.0, 0.85, attack=0.004, decay=dec) * amp * math.sin(2 * math.pi * base * ratio * t_s)
            for ratio, amp, dec in partials
        ) * 0.85

    # 4. pulse: crisp double-beep trading alert (987.77 Hz B5 x2)
    def pulse_fn(t_s: float) -> float:
        p1 = env(t_s, 0.0, 0.14, attack=0.005, decay=2.0) * math.sin(2 * math.pi * 987.77 * t_s)
        p2 = env(t_s, 0.20, 0.18, attack=0.005, decay=2.5) * math.sin(2 * math.pi * 987.77 * (t_s - 0.20))
        return (p1 + p2) * 0.72

    # 5. ping: bright sonar ping (1318.5 Hz E6 + subtle octave)
    def ping_fn(t_s: float) -> float:
        return env(t_s, 0.0, 0.50, attack=0.003, decay=7.0) * (
            0.75 * math.sin(2 * math.pi * 1318.51 * t_s) + 0.2 * math.sin(2 * math.pi * 2637.02 * t_s)
        ) * 0.85

    specs = (
        ("default.wav", 0.56, default_fn),
        ("chime.wav", 0.74, chime_fn),
        ("bell.wav", 0.85, bell_fn),
        ("pulse.wav", 0.40, pulse_fn),
        ("ping.wav", 0.50, ping_fn),
    )
    for filename, dur, fn in specs:
        (target_dir / filename).write_bytes(make_tone(dur, fn))
