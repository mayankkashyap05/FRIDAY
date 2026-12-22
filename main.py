from __future__ import annotations

import asyncio
from contextlib import nullcontext
import threading
import json
import sys
import re
import random
import time
from collections import OrderedDict, deque
import traceback
from pathlib import Path

from logger import setup_logger, log, log_tool
from config.audio import (
    AUDIO_END_GRACE_S, DEFAULT_BARGE_IN_MODE, DEFAULT_VOICE_PROFILES_PATH,
    PLAYBACK_OUTPUT_LATENCY_S, PLAYBACK_SLICE_BYTES, POST_TTS_ECHO_GUARD_S,
    SPEAKING_WATCHDOG_S, SPEAKING_WATCHDOG_TICK_S, STALE_PLAYBACK_DROP_S,
    WAKE_INTERRUPT_COOLDOWN_S, WAKE_RING_MAX_SECONDS, WAKE_RING_SECONDS,
    WAKE_TAIL_KEEP_S, WAKE_VOICE_IDENTITY_DEFAULT,
)

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


try:
    import sounddevice as sd
except (ImportError, OSError):
    # sounddevice may be installed while its native PortAudio library is absent.
    sd = None

try:
    import numpy as np
except ModuleNotFoundError:
    np = None

try:
    from google import genai
    from google.genai import types
except ModuleNotFoundError:
    genai = None
    types = None

if sys.platform == "darwin":
    try:
        from ui_mac import FridayUI, make_ui
    except Exception:
        from ui import FridayUI, make_ui
else:
    from ui import FridayUI, make_ui
from memory.memory_manager import (
    load_memory, update_memory, format_memory_for_prompt,
    should_extract_memory, extract_memory
)
from agent.resilience import ToolResult, run_sync_tool
from agent.loop_guard import LoopGuard

# Heavy action modules are imported lazily on-demand in _build_tool_handlers()
# to keep startup instantaneous (<0.5s) and prevent unused heavy ML modules from hogging memory.


def get_base_dir():
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent


BASE_DIR        = get_base_dir()
API_CONFIG_PATH = BASE_DIR / "config" / "api_keys.json"
PROMPT_PATH     = BASE_DIR / "core" / "prompt.txt"
LIVE_MODEL          = "models/gemini-3.1-flash-live-preview"
THINKING_LEVEL      = "low"  # Gemini 3.1 thinking depth: minimal | low | medium | high
CHANNELS            = 1
SEND_SAMPLE_RATE    = 16000
RECEIVE_SAMPLE_RATE = 24000
CHUNK_SIZE          = 1024

PHASE_IDLE, PHASE_LISTENING, PHASE_THINKING, PHASE_SPEAKING = (
    "idle", "listening", "thinking", "speaking"
)
#: Brief internal phase while a wake-word interrupt flushes the cancelled turn
#: and replays the ring's post-wake audio; the UI shows LISTENING.
PHASE_WAKE_INTERRUPTING = "wake_interrupting"
MAX_ROLLING_CHARS = 16000

#: 16 kHz int16 mono — bytes per second of raw mic PCM.
WAKE_RING_BYTES_PER_S = SEND_SAMPLE_RATE * 2

# Tools that legitimately hold the microphone for tens of seconds (wake-word
# guided setup records, trains and activates in one call). They are dispatched
# as background tasks so the Live socket keeps draining frames and answering
# keepalive pings instead of stalling until a 1011 timeout.
LONG_RUNNING_TOOLS = {"wake_word"}
# How long a background tool waits for a reconnecting session to become usable.
TOOL_READY_GRACE_S = 15.0

# Hands-free standby: a local wake-word listener runs while the Gemini mic
# path is closed. Idle activity is sampled twice a second; a short grace
# period after a wake enables "Hey Friday, open Chrome" without a pause.
WAKE_IDLE_TICK_S = 0.5
WAKE_STANDBY_GRACE_S = 1.5
MIC_ACTIVITY_RMS = 0.01       # ~327 int16: above room noise, below speech

# ── Voice barge-in gate (mic frames captured while FRIDAY is speaking) ──────
# The Live API can only cut off its own speech (default ActivityHandling
# START_OF_ACTIVITY_INTERRUPTS) when server-side VAD can *hear* the user, so
# near-end speech frames must reach the session during playback without letting
# FRIDAY's own acoustic echo trigger false interruptions. When playback PCM is
# flowing, `_EchoGuard` aligns the mic frame against the recent 24 kHz render
# reference (decimated to 8 kHz / 2 kHz) and forwards speech via multi-frame
# confirmation + pre-roll (or immediately for loud near-end speech); when no
# playback reference is active (e.g. unit-test injection), a conservative
# fallback envelope gate preserves early loud speech without blinding the gate.
BARGE_IN_RMS = 0.02           # fallback RMS floor for unreferenced mode
BARGE_IN_ECHO_FACTOR = 1.5    # fallback speech/echo ratio
BARGE_IN_ADAPT_S = 0.6        # fallback learning horizon when unreferenced
BARGE_IN_ECHO_ALPHA = 0.25    # fallback EMA smoothing (64 ms frames)
BARGE_IN_IMMEDIATE_RMS = 0.08 # high-SNR near-end speech passes with 0-frame lag
BARGE_IN_PREROLL_FRAMES = 1   # first 64 ms frame of a two-frame confirmation
BARGE_IN_REF_ACTIVE_TTL_S = 0.85

# After the provider reports `interrupted`, audio belonging to the cancelled
# turn may still be in flight. Incoming audio is discarded until that turn's
# `turn_complete` arrives, or this ceiling elapses — whichever comes first —
# so a missing provider event can never mute the session permanently.
INTERRUPT_STALE_AUDIO_GUARD_S = 2.0


_WAKE_ACTIVE_CHECK = None


def _wake_recording_active() -> bool:
    """True while the wake-word recorder/test owns the mic (see wake_word.py).

    Called from the PortAudio callback on every chunk, so the lookup is resolved
    once and then cached; any failure means "not recording".
    """
    global _WAKE_ACTIVE_CHECK
    check = _WAKE_ACTIVE_CHECK
    if check is None:
        try:
            from actions.wake_word import is_recording_active
            check = is_recording_active
        except Exception:
            return False
        _WAKE_ACTIVE_CHECK = check
    try:
        return bool(check())
    except Exception:
        return False


def _ensure_core_deps():
    missing = []
    if sd is None:
        missing.append("sounddevice or its PortAudio library")
    if genai is None or types is None:
        missing.append("google-genai")

    if not missing:
        return

    missing_str = ", ".join(missing)
    msg = (
        f"\nMissing dependencies: {missing_str}\n\n"
        "Install dependencies for this project:\n"
        f"  {sys.executable} -m pip install -r requirements.txt\n\n"
        "Tip: On Windows, make sure you install into the SAME Python you run.\n"
    )
    raise SystemExit(msg)


def _normalize_mode(text) -> str:
    """Map user wording to a canonical mode id, or '' if unknown."""
    m = (str(text or "").strip().lower()
         .replace("-", " ").replace("_", " "))
    aliases = {
        "normal": "normal", "default": "normal", "standard": "normal",
        "regular": "normal", "profonal": "normal", "professional": "normal",
        "romantic": "girlfriend", "romantic girlfriend": "girlfriend",
        "girlfriend": "girlfriend", "girl": "girlfriend",
        "crazy friend": "crazy_friend", "crazy_friend": "crazy_friend",
        "crazy": "crazy_friend", "funny friend": "crazy_friend",
        "friend": "friend", "friendly": "friend",
        "butler": "butler", "batman's butler": "butler", "butler mode": "butler",
        "alfred": "butler", "servant": "butler",
        "casual": "casual", "chill": "casual",
    }
    m = aliases.get(m, m)
    valid = {"normal", "girlfriend", "crazy_friend", "butler", "friend", "casual"}
    return m if m in valid else ""


VOICES = {
    "Achernar":      "mayin (Soft)",
    "Achird":        "do'stona (Friendly)",
    "Algenib":       "bo'g'iq (Gravelly)",
    "Algieba":       "silliq (Smooth)",
    "Alnilam":       "qat'iy (Firm)",
    "Aoede":         "engil ayol (Breezy)",
    "Autonoe":       "yorqin (Bright)",
    "Callirrhoe":    "erkin (Easy-going)",
    "Charon":        "chuqur erkak (Informative)",
    "Despina":       "silliq (Smooth)",
    "Enceladus":     "nafasli (Breathy)",
    "Erinome":       "aniq (Clear)",
    "Fenrir":        "qattiq erkak (Excitable)",
    "Gacrux":        "etuk (Mature)",
    "Iapetus":       "aniq (Clear)",
    "Kore":          "jonli ayol (Firm)",
    "Laomedeia":     "quvnoq (Upbeat)",
    "Leda":          "yoshlik (Youthful)",
    "Orus":          "qat'iy erkak (Firm)",
    "Puck":          "quvnoq erkak (Upbeat)",
    "Pulcherrima":   "dadil (Forward)",
    "Rasalgethi":    "ma'lumotli (Informative)",
    "Sadachbia":     "jonli (Lively)",
    "Sadaltager":    "bilimdon (Knowledgeable)",
    "Schedar":       "tinch (Even)",
    "Sulafat":       "iliq (Warm)",
    "Umbriel":       "erkin (Easy-going)",
    "Vindemiatrix":  "muloyim (Gentle)",
    "Zephyr":        "yorqin ayol (Bright)",
    "Zubenelgenubi": "oddiy (Casual)",
}
VOICE_NAMES = list(VOICES.keys())


def _normalize_voice(text) -> str:
    """Map user wording to a canonical Gemini voice name, or '' if unknown."""
    v = (str(text or "").strip().lower()
         .replace("-", " ").replace("_", " "))
    aliases = {
        "default": "Aoede", "auto": "Aoede", "standart": "Aoede",
        "standard": "Aoede", "normal": "Aoede", "classic": "Aoede",
        "aoede": "Aoede", "charon": "Charon", "fenrir": "Fenrir",
        "kore": "Kore", "puck": "Puck", "zephyr": "Zephyr",
        "ayol": "Aoede", "erkak": "Charon",
    }
    v = aliases.get(v, v.title())
    return v if v in VOICE_NAMES else ""


def _get_style_from_memory(memory: dict | None) -> tuple[str, str]:
    """
    Returns (mode, mood).
    Stored under preferences.assistant_mode / preferences.assistant_mood.
    """
    if not memory:
        return ("normal", "calm")

    prefs = memory.get("preferences", {}) if isinstance(memory, dict) else {}

    mode_entry = prefs.get("assistant_mode")
    mood_entry = prefs.get("assistant_mood")

    mode = mode_entry.get("value") if isinstance(mode_entry, dict) else mode_entry
    mood = mood_entry.get("value") if isinstance(mood_entry, dict) else mood_entry

    mode = _normalize_mode(mode) or "normal"
    mood = (str(mood or "").strip().lower() or "calm")

    valid_moods = {"calm", "playful", "romantic", "strict"}

    if mood not in valid_moods:
        mood = "calm"

    return (mode, mood)


def _get_voice_from_memory(memory: dict | None) -> str:
    """Returns the saved Gemini voice name (defaults to Aoede)."""
    prefs = memory.get("preferences", {}) if isinstance(memory, dict) else {}
    entry = prefs.get("assistant_voice")
    voice = entry.get("value") if isinstance(entry, dict) else entry
    voice = _normalize_voice(voice)
    return voice or "Aoede"


def _speech_should_release(silent_for: float, queue_empty: bool) -> bool:
    """True when a still-raised "speaking" flag should be dropped.

    Shared by the player loop (which releases as soon as a finished turn's
    audio has drained) and the watchdog (which releases a flag nothing else
    cleared). Keeping it in one place is what stops the two from disagreeing
    about when speech ends -- the previous watchdog used a fixed 25s ceiling
    while the player used a single ``queue.empty()`` sample.
    """
    return bool(queue_empty) and silent_for > AUDIO_END_GRACE_S


def _abort_or_stop_stream(stream) -> bool:
    """Discard queued output audio immediately via ``abort()`` when available.

    Falls back to ``stop()`` for minimal stream wrappers/fakes. Always invoke
    from the single playback worker thread so PortAudio stream state transitions
    never race concurrently with ``stream.write()``.
    """
    if stream is None:
        return False
    abort_fn = getattr(stream, "abort", None)
    if callable(abort_fn):
        try:
            abort_fn()
            return True
        except Exception as exc:
            print(
                f"[Audio] ⚠️ stream.abort failed ({type(exc).__name__}); "
                "falling back to stop()"
            )
    stop_fn = getattr(stream, "stop", None)
    if callable(stop_fn):
        try:
            stop_fn()
        except Exception as exc:
            print(f"[Audio] ⚠️ stream.stop failed ({type(exc).__name__})")
    return False


class _WakeRingBuffer:
    """Thread-safe rolling PCM ring for zero-clip wake→command handoff.

    The PortAudio callback pushes every AEC-cleaned 16 kHz int16 frame here
    (one continuous capture stream, never reopened on state change). When the
    local wake detector fires, ``tail()`` atomically returns the most recent
    ``seconds`` of audio — covering the tail of "Hey Friday" and the first
    words of a command spoken in the same breath — so the Live API sender sees
    an unbroken PCM stream from wake detection onward.
    """

    def __init__(self, max_seconds: float = WAKE_RING_SECONDS,
                 bytes_per_second: int = WAKE_RING_BYTES_PER_S):
        seconds = max(0.5, min(float(max_seconds), WAKE_RING_MAX_SECONDS))
        self._max_bytes = max(1, int(round(seconds * bytes_per_second)))
        self._frames: deque[bytes] = deque()
        self._size = 0
        self._lock = threading.Lock()

    def push(self, data: bytes) -> None:
        if not data:
            return
        with self._lock:
            self._frames.append(bytes(data))
            self._size += len(data)
            while self._size > self._max_bytes and len(self._frames) > 1:
                self._size -= len(self._frames.popleft())

    def tail(self, seconds: float = WAKE_TAIL_KEEP_S) -> bytes:
        """Return up to ``seconds`` of the newest PCM, in chronological order."""
        limit = int(round(float(seconds) * WAKE_RING_BYTES_PER_S))
        if limit <= 0:
            return b""
        with self._lock:
            chunks = []
            total = 0
            for frame in reversed(self._frames):
                chunks.append(frame)
                total += len(frame)
                if total >= limit:
                    break
            if not chunks:
                return b""
            joined = b"".join(reversed(chunks))
            return joined[-limit:]

    def clear(self) -> None:
        with self._lock:
            self._frames.clear()
            self._size = 0

    @property
    def total_bytes(self) -> int:
        with self._lock:
            return self._size

    def stats(self) -> dict:
        with self._lock:
            return {
                "frames": len(self._frames),
                "bytes": self._size,
                "seconds": round(self._size / WAKE_RING_BYTES_PER_S, 3),
                "capacity_s": round(self._max_bytes / WAKE_RING_BYTES_PER_S, 3),
            }


class _EchoGuard:
    """Playback-reference-assisted acoustic echo gate & onset detector.

    Maintains a 1024 ms circular buffer of the assistant's own 24 kHz PCM
    render output decimated cleanly (3:1) to 8 kHz. During active playback,
    each 64 ms 16 kHz mic frame (decimated 2:1 to 8 kHz) is aligned against the
    render ring via O(N log N) FFT cross-correlation across 0..960 ms, then
    projected onto causal 2 kHz reverb-tail + 8 kHz direct/HF subspaces to
    estimate near-end speech residual energy separately from speaker echo.
    """

    REF_LEN_8K = 8192   # 1024 ms @ 8 kHz -> up to 960 ms speaker-to-mic delay
    MIC_LEN_8K = 512    # 64 ms @ 8 kHz (for CHUNK_SIZE == 1024 @ 16 kHz)
    _OFFS_2K = (-2, -1, 0, 1, 2) + tuple(range(6, 270, 10))
    _OFFS_HF = (-3, -2, -1, 0, 1, 2, 3, 4, 6, 8, 12, 16, 24, 32, 48, 96, 144)

    def __init__(self, lock: threading.Lock):
        self._lock = lock
        self._ref_ring = np.zeros(self.REF_LEN_8K, dtype=np.float32) if np is not None else None
        self._render_rem = np.zeros(0, dtype=np.float32) if np is not None else None
        self._has_render = False
        self._last_render_ts = 0.0
        self._noise_floor = 0.004
        self._hits = 0
        self._hangover = 0

        # Bounded diagnostic counters (read safely under self._lock)
        self.frames_evaluated = 0
        self.echo_blocked = 0
        self.speech_accepted = 0
        self.preroll_flushes = 0
        self.echo_cancelled_frames = 0
        self.last_res_est = 0.0
        self.last_r2 = 0.0

    def reset_turn_gates(self) -> None:
        with self._lock:
            self._hits = 0
            self._hangover = 0

    def reset_reference(self) -> None:
        with self._lock:
            if self._ref_ring is not None:
                self._ref_ring.fill(0.0)
            if self._render_rem is not None:
                self._render_rem = np.zeros(0, dtype=np.float32)
            self._has_render = False
            self._last_render_ts = 0.0
            self._hits = 0
            self._hangover = 0

    def reset_session(self) -> None:
        self.reset_reference()
        with self._lock:
            self._noise_floor = 0.004
            self.last_res_est = 0.0
            self.last_r2 = 0.0

    def has_active_reference(self, now: float | None = None) -> bool:
        t = time.monotonic() if now is None else now
        with self._lock:
            return bool(self._has_render and (t - self._last_render_ts <= BARGE_IN_REF_ACTIVE_TTL_S))

    def push_render_pcm(self, pcm_bytes: bytes) -> None:
        if np is None or self._ref_ring is None or not pcm_bytes:
            return
        usable = len(pcm_bytes) - (len(pcm_bytes) % 2)
        if usable <= 0:
            return
        samples = np.frombuffer(pcm_bytes[:usable], dtype="<i2").astype(np.float32) / 32768.0
        self.push_render_samples_24k(samples)

    def push_render_samples_24k(self, samples_24k) -> None:
        if np is None or self._ref_ring is None or samples_24k is None or len(samples_24k) == 0:
            return
        now = time.monotonic()
        with self._lock:
            if self._render_rem is not None and self._render_rem.size:
                combined = np.concatenate((self._render_rem, samples_24k))
            else:
                combined = samples_24k
            n3 = (len(combined) // 3) * 3
            rem = len(combined) - n3
            if n3 == 0:
                self._render_rem = combined.astype(np.float32, copy=True)
                return
            self._render_rem = combined[n3:].astype(np.float32, copy=True) if rem else np.zeros(0, dtype=np.float32)
            dec = combined[:n3].reshape(-1, 3).mean(axis=1).astype(np.float32)
            k = len(dec)
            if k >= self.REF_LEN_8K:
                self._ref_ring[:] = dec[-self.REF_LEN_8K:]
            else:
                self._ref_ring[:-k] = self._ref_ring[k:]
                self._ref_ring[-k:] = dec
            self._has_render = True
            self._last_render_ts = now

    def evaluate(self, samples_16k: "np.ndarray", *, tail_only: bool = False) -> tuple[bool, bool, float, float]:
        """Classify one 16 kHz normalized frame: (forward, flush_preroll, res_est, r2_best)."""
        if np is None or self._ref_ring is None:
            return False, False, 0.0, 0.0
        with self._lock:
            ref_copy = self._ref_ring.copy()
            noise_floor = self._noise_floor

        mic_rms = float(np.sqrt(np.mean(samples_16k * samples_16k)))
        r2_best = 0.0
        res_est = mic_rms

        if mic_rms < 1e-6:
            speech_like = False
        elif len(samples_16k) != CHUNK_SIZE:
            thresh = max(0.009, 2.3 * noise_floor)
            speech_like = mic_rms >= thresh
        else:
            x = samples_16k.reshape(-1, 2).mean(axis=1).astype(np.float32)
            x_ac = x - float(np.mean(x))
            x_energy = float(np.dot(x_ac, x_ac))
            ref_rms = float(np.sqrt(np.mean(ref_copy * ref_copy)))

            if ref_rms < 0.0025 or x_energy < 1e-8:
                thresh = max(0.009, 2.3 * noise_floor)
                speech_like = mic_rms >= thresh
            else:
                n_fft = self.REF_LEN_8K
                r_fft = np.fft.rfft(ref_copy, n=n_fft)
                x_fft = np.fft.rfft(x_ac[::-1], n=n_fft)
                conv = np.fft.irfft(r_fft * x_fft, n=n_fft)
                r2_csum = np.concatenate(([0.0], np.cumsum(ref_copy.astype(np.float64) ** 2)))
                ends = np.arange(self.MIC_LEN_8K - 1, n_fft)
                starts = ends - (self.MIC_LEN_8K - 1)
                win_e = r2_csum[starts + self.MIC_LEN_8K] - r2_csum[starts]

                min_win_e = max(self.MIC_LEN_8K * (0.002 ** 2), 0.008 * float(np.max(win_e)))
                valid = win_e >= min_win_e
                if not np.any(valid):
                    thresh = max(0.009, 2.3 * noise_floor)
                    speech_like = mic_rms >= thresh
                else:
                    ncc_curve = np.zeros_like(win_e)
                    ncc_curve[valid] = np.clip(
                        np.abs(conv[ends[valid]]) / np.sqrt(win_e[valid] * x_energy),
                        0.0,
                        1.0,
                    )
                    best_start = int(starts[int(np.argmax(ncc_curve))])

                    # 2 kHz reverb-tail subspace projection (0..135 ms @ 0.5 ms/sample)
                    ref_2k = ref_copy.reshape(-1, 4).mean(axis=1)
                    x_2k = x_ac.reshape(-1, 4).mean(axis=1)
                    b2 = best_start // 4
                    m2 = len(x_2k)
                    cols = []
                    for off in self._OFFS_2K:
                        s = b2 - off
                        if s >= 0 and s + m2 <= len(ref_2k):
                            col = ref_2k[s:s + m2]
                            if float(np.dot(col, col)) > 1e-8:
                                cols.append(col - float(np.mean(col)))
                    r2_wav = 0.0
                    if cols:
                        a_mat = np.column_stack(cols).astype(np.float64)
                        ata = a_mat.T @ a_mat
                        reg = 1e-5 * m2 + 0.01 * float(np.trace(ata)) / len(cols)
                        ata[np.diag_indices_from(ata)] += reg
                        w = np.linalg.solve(ata, a_mat.T @ x_2k.astype(np.float64))
                        res_2k = x_2k.astype(np.float64) - (a_mat @ w)
                        x2k_e = float(np.mean(x_2k.astype(np.float64) ** 2)) or 1e-12
                        r2_wav = max(0.0, 1.0 - float(np.mean(res_2k ** 2)) / x2k_e)

                    # 8 kHz direct-path + early high-frequency reflection fit
                    cols_hf = []
                    for off in self._OFFS_HF:
                        s = best_start - off
                        if s >= 0 and s + self.MIC_LEN_8K <= n_fft:
                            col = ref_copy[s:s + self.MIC_LEN_8K]
                            if float(np.dot(col, col)) > 1e-8:
                                cols_hf.append(col - float(np.mean(col)))
                    r2_hf = 0.0
                    if cols_hf:
                        ah = np.column_stack(cols_hf).astype(np.float64)
                        atah = ah.T @ ah
                        regh = 1e-5 * self.MIC_LEN_8K + 0.015 * float(np.trace(atah)) / len(cols_hf)
                        atah[np.diag_indices_from(atah)] += regh
                        wh = np.linalg.solve(atah, ah.T @ x_ac.astype(np.float64))
                        res_h = x_ac.astype(np.float64) - (ah @ wh)
                        xh_e = float(np.mean(x_ac.astype(np.float64) ** 2)) or 1e-12
                        r2_hf = max(0.0, 1.0 - float(np.mean(res_h ** 2)) / xh_e)

                    r2_best = max(r2_wav, r2_hf)
                    noise_gate = max(0.009, 2.3 * noise_floor)
                    # A sparse reflection bank can miss a strong, off-grid room
                    # reflection. Test whether a second render delay explains
                    # the remaining HF energy before counting it as onset.
                    if cols_hf and 0.50 <= r2_best < 0.80:
                        radius = 4 * max(self._OFFS_2K)
                        lo = max(0, best_start - radius)
                        hi = min(len(win_e), best_start + radius + 1)
                        segment = ref_copy[lo:hi + self.MIC_LEN_8K - 1]
                        corr = np.correlate(segment, res_h.astype(np.float32), "valid")
                        gain_e = corr.astype(np.float64) ** 2 / np.maximum(win_e[lo:hi], 1e-12)
                        explained = float(np.max(gain_e)) / self.MIC_LEN_8K
                        refined = 1.0 - max(0.0, float(np.mean(res_h ** 2)) - explained) / xh_e
                        # Preserve independent double-talk energy. A second
                        # delay is decisive only below the existing residual floor.
                        leftover = mic_rms * np.sqrt(1.0 - refined)
                        predicted = mic_rms * np.sqrt(max(0.0, refined))
                        if leftover < max(noise_gate, 0.22 * predicted):
                            r2_best = max(r2_best, refined)
                    res_est = mic_rms * float(np.sqrt(max(0.0, 1.0 - r2_best)))
                    pred_est = mic_rms * float(np.sqrt(r2_best))
                    res_floor = max(noise_gate, 0.22 * pred_est)
                    is_echo = (r2_best >= 0.80) or (res_est < res_floor)
                    speech_like = (mic_rms >= noise_gate) and (not is_echo)

        with self._lock:
            self.frames_evaluated += 1
            self.last_res_est = res_est
            self.last_r2 = r2_best
            if tail_only:
                # Idle speech needs no onset confirmation. Only suppress a
                # positive match to recently interrupted output.
                return r2_best < 0.80, False, res_est, r2_best
            if not speech_like and res_est < 0.015:
                self._noise_floor += 0.04 * (min(mic_rms, res_est) - self._noise_floor)
            if speech_like:
                was_passing = (self._hits >= 2) or (self._hangover > 0)
                prev_hits = self._hits
                if res_est >= BARGE_IN_IMMEDIATE_RMS and r2_best < 0.50:
                    self._hits = 2
                    self._hangover = 3
                    flush_pr = (not was_passing) and (prev_hits >= 1)
                else:
                    self._hits += 1
                    if self._hits >= 2:
                        self._hangover = 3
                        flush_pr = (not was_passing) and (prev_hits >= 1)
                    else:
                        self.echo_blocked += 1
                        return False, False, res_est, r2_best
                self.speech_accepted += 1
                if flush_pr:
                    self.preroll_flushes += 1
                return True, flush_pr, res_est, r2_best

            self._hits = 0
            if self._hangover > 0:
                self._hangover -= 1
                self.speech_accepted += 1
                return True, False, res_est, r2_best
            self.echo_blocked += 1
            return False, False, res_est, r2_best

    def cancel_echo(self, samples_16k: "np.ndarray", raw_pcm=None):
        """Subtract the aligned playback echo from one normalised 16 kHz frame.

        ``samples_16k`` is float32 in [-1, 1]; ``raw_pcm`` is the original
        int16 frame returned untouched when no echo reference is active.
        Returns int16 PCM suitable for the local wake detector and (in
        ``wake_word`` mode) for Gemini Live. Uses the same playback-reference
        ring and regularised multi-tap fit as ``evaluate()`` so FRIDAY's own
        speaker output — including phrases containing "Friday" — does not mask
        or self-trigger the wake word. Passes the raw frame through untouched
        when no render reference is active or no echo is explained.
        """
        if np is None or self._ref_ring is None or samples_16k is None:
            return raw_pcm
        try:
            if len(samples_16k) != CHUNK_SIZE:
                return raw_pcm
            if not self.has_active_reference():
                return raw_pcm
            with self._lock:
                ref_copy = self._ref_ring.copy()
            if float(np.sqrt(np.mean(ref_copy * ref_copy))) < 0.0025:
                return raw_pcm
            x = samples_16k.reshape(-1, 2).mean(axis=1).astype(np.float32)
            x_ac = x - float(np.mean(x))
            x_energy = float(np.dot(x_ac, x_ac))
            if x_energy < 1e-8:
                return raw_pcm

            n_fft = self.REF_LEN_8K
            r_fft = np.fft.rfft(ref_copy, n=n_fft)
            x_fft = np.fft.rfft(x_ac[::-1], n=n_fft)
            conv = np.fft.irfft(r_fft * x_fft, n=n_fft)
            r2_csum = np.concatenate(([0.0], np.cumsum(ref_copy.astype(np.float64) ** 2)))
            ends = np.arange(self.MIC_LEN_8K - 1, n_fft)
            starts = ends - (self.MIC_LEN_8K - 1)
            win_e = r2_csum[starts + self.MIC_LEN_8K] - r2_csum[starts]
            min_win_e = max(self.MIC_LEN_8K * (0.002 ** 2), 0.008 * float(np.max(win_e)))
            valid = win_e >= min_win_e
            if not np.any(valid):
                return raw_pcm
            ncc = np.zeros_like(win_e)
            ncc[valid] = np.clip(
                np.abs(conv[ends[valid]]) / np.sqrt(win_e[valid] * x_energy), 0.0, 1.0
            )
            best_start = int(starts[int(np.argmax(ncc))])

            cols_hf = []
            for off in self._OFFS_HF:
                s = best_start - off
                if s >= 0 and s + self.MIC_LEN_8K <= n_fft:
                    col = ref_copy[s:s + self.MIC_LEN_8K]
                    if float(np.dot(col, col)) > 1e-8:
                        cols_hf.append(col - float(np.mean(col)))
            if not cols_hf:
                return raw_pcm
            ah = np.column_stack(cols_hf).astype(np.float64)
            atah = ah.T @ ah
            regh = 1e-5 * self.MIC_LEN_8K + 0.015 * float(np.trace(atah)) / len(cols_hf)
            atah[np.diag_indices_from(atah)] += regh
            wh = np.linalg.solve(atah, ah.T @ x_ac.astype(np.float64))
            echo_h = ah @ wh
            res_h = x_ac.astype(np.float64) - echo_h
            xh_e = float(np.mean(x_ac.astype(np.float64) ** 2)) or 1e-12
            r2_hf = max(0.0, 1.0 - float(np.mean(res_h ** 2)) / xh_e)
            if r2_hf < 0.20:
                return raw_pcm

            # 0.92 gain avoids over-cancellation artifacts while removing the
            # bulk of the direct + early-reflection speaker bleed.
            echo_16 = np.repeat(echo_h.astype(np.float32), 2) * 0.92
            cleaned = np.asarray(samples_16k, dtype=np.float32) - echo_16
            with self._lock:
                self.echo_cancelled_frames += 1
            return np.clip(np.rint(cleaned * 32768.0), -32768, 32767).astype(np.int16)
        except Exception:
            return raw_pcm

    def stats(self) -> dict:
        with self._lock:
            return {
                "frames_evaluated": self.frames_evaluated,
                "echo_blocked": self.echo_blocked,
                "speech_accepted": self.speech_accepted,
                "preroll_flushes": self.preroll_flushes,
                "echo_cancelled_frames": self.echo_cancelled_frames,
                "noise_floor": round(self._noise_floor, 5),
                "last_res_est": round(self.last_res_est, 5),
                "last_r2": round(self.last_r2, 4),
                "has_render": self._has_render,
            }


def _get_api_key() -> str:
    from api_keys import next_key
    return next_key()


def _looks_like_quota(err: str) -> bool:
    e = (err or "").lower()
    return any(tok in e for tok in ("resource_exhausted", "429", "quota", "rate limit"))


def _load_system_prompt() -> str:
    try:
        return PROMPT_PATH.read_text(encoding="utf-8")
    except Exception:
        return (
            "You are Friday, a sharp and efficient AI assistant. "
            "Be concise, direct, and always use the provided tools to complete tasks. "
            "Never simulate or guess results — always call the appropriate tool."
        )


# ── Hafıza ────────────────────────────────────────────────────────────────────
_last_memory_input = ""
_memory_lock       = threading.Lock()
_memory_running    = False


def _update_memory_async(user_text: str, assistant_text: str) -> None:
    global _last_memory_input, _memory_running

    user_text   = (user_text   or "").strip()
    assistant_text = (assistant_text or "").strip()

    if len(user_text) < 5 or user_text == _last_memory_input:
        return

    with _memory_lock:
        if _memory_running:
            print("[Memory] ⏳ Already extracting — skipping this turn.")
            return
        _memory_running = True

    _last_memory_input = user_text

    try:
        if not should_extract_memory(user_text, assistant_text):
            return
        data = extract_memory(user_text, assistant_text)
        if data:
            update_memory(data)
            print(f"[Memory] ✅ {list(data.keys())}")
    except Exception as e:
        from api_keys import safe_error_message
        print(f"[Memory] ⚠️ {safe_error_message(e)}")
    finally:
        with _memory_lock:
            _memory_running = False


# ── Tool declarations ─────────────────────────────────────────────────────────
TOOL_DECLARATIONS = [
    {
        "name": "open_app",
        "description": (
            "Opens any application on the Windows computer. "
            "Use this whenever the user asks to open, launch, or start any app, "
            "website, or program. Always call this tool — never just say you opened it."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "app_name": {
                    "type": "STRING",
                    "description": "Application name or a safe http(s)/ms-settings URL"
                },
                "action": {"type": "STRING", "description": "open | focus | is_running | status | list (default: open)"},
                "focus_if_running": {"type": "BOOLEAN", "description": "Focus an existing window instead of launching a duplicate"},
                "url": {"type": "STRING", "description": "Optional http(s) or ms-settings URL to open"},
                "args": {"type": "ARRAY", "items": {"type": "STRING"}, "description": "Safe arguments for an explicit executable"},
                "refresh": {"type": "BOOLEAN", "description": "Rebuild the cached Windows app index"}
            },
            "required": ["app_name"]
        }
    },
    {
        "name": "web_search",
        "description": (
            "Searches the web with grounded sources: concise answers, news, "
            "quick voice-ready answers, and structured comparisons."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query":   {"type": "STRING", "description": "Search query"},
                "mode":    {"type": "STRING", "description": "search | news | compare | quick | answer"},
                "items":   {"type": "ARRAY", "items": {"type": "STRING"},
                            "description": "Items to compare (a comma-separated string also works)"},
                "aspect":  {"type": "STRING", "description": "price | specs | reviews | general"},
                "time_range": {"type": "STRING", "description": "day | week | month | year"},
                "region":  {"type": "STRING", "description": "Search region e.g. in-en, us-en, wt-wt"},
                "max_results": {"type": "INTEGER", "description": "1-10 fallback results (default 5)"},
                "include_sources": {"type": "BOOLEAN", "description": "Append up to 5 citations (default true)"},
                "fresh":   {"type": "BOOLEAN", "description": "Bypass the 5-minute search cache"},
            },
            "required": []
        }
    },
    {
        "name": "weather_report",
        "description": "Gets live Open-Meteo weather, forecasts and optional air quality.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "city": {"type": "STRING", "description": "City name; omit for saved city"},
                "time": {"type": "STRING", "description": "now | today | tonight | morning | tomorrow | week | weekend | weekday"},
                "units": {"type": "STRING", "description": "metric (default) or imperial"},
                "include_aqi": {"type": "BOOLEAN", "description": "Include US AQI and PM2.5"},
                "open_browser": {"type": "BOOLEAN", "description": "Also open Google Weather (default false)"},
            },
            "required": []
        }
    },
    {
        "name": "send_message",
        "description": "Sends a text message via WhatsApp, Telegram, or other messaging platform.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "receiver":     {"type": "STRING", "description": "Contact name, phone number, or @username"},
                "message_text": {"type": "STRING", "description": "The message to send (Unicode is safe)"},
                "platform":     {"type": "STRING", "description": "whatsapp | instagram | telegram | other app (default: whatsapp)"},
                "send":         {"type": "BOOLEAN", "description": "Press Enter to send (default true)"},
                "dry_run":      {"type": "BOOLEAN", "description": "Draft only; never press Enter"},
                "web":          {"type": "BOOLEAN", "description": "Use wa.me web deep link instead of the desktop app"}
            },
            "required": ["receiver", "message_text"]
        }
    },
    {
        "name": "reminder",
        "description": "Sets a timed reminder using Windows Task Scheduler.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":     {"type": "STRING", "description": "set | list | delete | clear (default: set)"},
                "date":       {"type": "STRING", "description": "Date in YYYY-MM-DD format"},
                "time":       {"type": "STRING", "description": "Time in HH:MM or 3:30 PM"},
                "when":       {"type": "STRING", "description": "'in 15 minutes', 'tomorrow 09:00', ISO-8601"},
                "in_minutes": {"type": "NUMBER", "description": "Minutes from now"},
                "in_hours":   {"type": "NUMBER", "description": "Hours from now"},
                "in_seconds": {"type": "NUMBER", "description": "Seconds from now"},
                "repeat":     {"type": "STRING", "description": "once | daily | weekly (default: once)"},
                "message":    {"type": "STRING", "description": "Reminder message text"}
            },
            "required": ["message"]
        }
    },
    {
        "name": "youtube_video",
        "description": (
            "Controls YouTube deterministically. Use for: opening YouTube, searching and "
            "playing videos (by query, URL or search-result index), pause/resume/toggle, "
            "seeking, next/previous, volume/mute, playback speed, fullscreen/theater/"
            "miniplayer/captions, ad skipping, now-playing status, summaries, video info "
            "and category charts/trending. 'play' with no arguments resumes the loaded video."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {
                    "type": "STRING",
                    "description": (
                        "open | search | play | pause | resume | toggle_play | seek | "
                        "forward | rewind | restart | next | previous | volume | mute | "
                        "unmute | speed | fullscreen | theater | miniplayer | captions | "
                        "skip_ad | now_playing | summarize | get_info | trending | close "
                        "(default: play; aliases such as play_pause, skip, cc are accepted)"
                    ),
                },
                "query":   {"type": "STRING", "description": "Search query for search/play/summarize/get_info"},
                "url":     {"type": "STRING", "description": "YouTube video URL"},
                "index":   {"type": "INTEGER", "description": "1-based result number from the last search/charts list"},
                "seconds": {"type": "NUMBER", "description": "Absolute seek position in seconds, or seconds to play from"},
                "offset":  {"type": "NUMBER", "description": "Relative seek offset in seconds (e.g. 15 or -10)"},
                "timestamp": {"type": "STRING", "description": "Seek position as 90, 1:30, 01:02:05 or 2m30s"},
                "volume":  {"type": "NUMBER", "description": "Volume 0-100 (0 also mutes)"},
                "speed":   {"type": "NUMBER", "description": "Playback rate 0.25-4.0 (1.0 is normal)"},
                "category": {"type": "STRING", "description": "Charts category: general | music | gaming | movies | podcasts"},
                "include_shorts": {"type": "BOOLEAN", "description": "Include Shorts in search results (default: false)"},
                "region":  {"type": "STRING", "description": "Country code for charts e.g. IN, US"},
                "open":    {"type": "BOOLEAN", "description": "Also open the YouTube results page for search"},
                "enabled": {"type": "BOOLEAN", "description": "Explicit on/off for theater, captions, miniplayer, fullscreen"},
                "save":    {"type": "BOOLEAN", "description": "Save summary to Notepad (summarize only)"},
            },
            "required": []
        }
    },
    {
        "name": "screen_process",
        "description": (
            "Captures and analyzes the screen or webcam image and RETURNS the analysis "
            "as text. MUST be called when user asks what is on screen, what you see, "
            "analyze my screen, look at camera, etc. You have NO visual ability without "
            "this tool. After it returns, speak the result naturally. "
            "No other vision channel exists — this is the only way to see."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "angle": {"type": "STRING", "description": "screen | window | region | camera (default: screen)"},
                "text":  {"type": "STRING", "description": "The question or instruction about the captured image"},
                "detail": {"type": "STRING", "description": "fast | balanced | high | ocr (default: balanced)"},
                "monitor": {"type": "INTEGER", "description": "0 = all monitors, 1 = primary (default), 2+ = secondary"},
                "region": {"type": "ARRAY", "items": {"type": "INTEGER"}, "description": "[x, y, width, height] for angle=region"},
                "save_path": {"type": "STRING", "description": "Optional path to save the captured JPEG"},
                "concise": {"type": "BOOLEAN", "description": "2-3 sentence voice answer (default true)"},
                "camera_index": {"type": "INTEGER", "description": "Optional webcam index"}
            },
            "required": ["text"]
        }
    },
    {
        "name": "computer_settings",
        "description": (
            "Controls the computer: volume, brightness, window management, keyboard shortcuts, "
            "typing text on screen, closing apps, fullscreen, dark mode, WiFi, restart, shutdown, "
            "scrolling, tab management, zoom, screenshots, lock screen, refresh/reload page, "
            "media playback (play/pause/next/previous), and per-app volume "
            "(e.g. 'mute Discord', 'lower Spotify only'); exact volume_get / "
            "brightness_get queries, explicit dark_mode_on / light_mode_on, "
            "toggle_mute / unmute_app / list_audio_apps, cancel_shutdown, "
            "sleep_pc and hibernate. "
            "Use for ANY single computer control command. NEVER route to agent_task."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":      {"type": "STRING", "description": "The action to perform"},
                "description": {"type": "STRING", "description": "Natural language description of what to do"},
                "value":       {"type": "STRING", "description": "Optional value: volume level, text to type, etc."},
                "app_name":    {"type": "STRING", "description": "App name for per-app volume (e.g. 'Spotify' for app_volume/mute_app)"}
            },
            "required": []
        }
    },
    {
        "name": "browser_control",
        "description": (
            "Controls the web browser. Use for: opening websites, searching the web, "
            "clicking elements, filling forms, scrolling, any web-based task."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":      {"type": "STRING", "description": "go_to | search | click | type | fill | snapshot | hover | select | wait_for | extract_links | extract_text | screenshot | back | forward | reload | page_info | new_tab | list_tabs | switch_tab | close_tab | scroll | fill_form | smart_click | smart_type | get_text | press | close"},
                "url":         {"type": "STRING", "description": "URL for go_to action"},
                "query":       {"type": "STRING", "description": "Search query for search action"},
                "selector":    {"type": "STRING", "description": "CSS selector or semantic target for click/type"},
                "value":       {"type": "STRING", "description": "Value for select action"},
                "index":       {"type": "INTEGER", "description": "1-based tab index"},
                "text":        {"type": "STRING", "description": "Text to click or type"},
                "description": {"type": "STRING", "description": "Element description for smart_click/smart_type"},
                "direction":   {"type": "STRING", "description": "up or down for scroll"},
                "key":         {"type": "STRING", "description": "Key name for press action"},
                "incognito":   {"type": "BOOLEAN", "description": "Open in private/incognito mode"},
                "allow_local": {"type": "BOOLEAN", "description": "Permit explicit localhost/private URLs"},
                "press_enter": {"type": "BOOLEAN", "description": "Press Enter after type/fill"},
                "timeout":     {"type": "INTEGER", "description": "wait_for timeout in seconds (1-30)"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "file_controller",
        "description": (
            "Manages files and folders: list, create, delete, move, copy, rename, read, write, "
            "find, disk usage, zip/unzip, and full auto-organization. The 'organize' action "
            "groups loose files into category subfolders (Images, Documents, Spreadsheets, "
            "Code, ...) in mode by_type, by month in by_date, or by AI in mode ai. Use "
            "dry_run=true to preview first. 'undo_organize' restores the last run."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":      {"type": "STRING", "description": "list | create_file | create_folder | delete | move | copy | rename | read | write | find | largest | disk_usage | organize_desktop | organize | undo_organize | info | zip | unzip | duplicates | search_content | recent"},
                "path":        {"type": "STRING", "description": "File/folder path or shortcut: desktop, downloads, documents, home"},
                "scope":       {"type": "STRING", "description": "For organize: desktop | downloads | documents | pictures | music | videos | home | <custom path>"},
                "mode":        {"type": "STRING", "description": "For organize: by_type (default) | by_date | ai"},
                "dry_run":     {"type": "BOOLEAN", "description": "For organize: preview only, move nothing"},
                "include_subfolders": {"type": "BOOLEAN", "description": "For organize: also process files in subfolders"},
                "destination": {"type": "STRING", "description": "Destination path for move/copy/zip/unzip"},
                "new_name":    {"type": "STRING", "description": "New name for rename"},
                "content":     {"type": "STRING", "description": "Content for create_file/write"},
                "name":        {"type": "STRING", "description": "File name to search for"},
                "extension":   {"type": "STRING", "description": "File extension to search (e.g. .pdf)"},
                "count":       {"type": "INTEGER", "description": "Number of results for largest/recent"},
                "text":        {"type": "STRING", "description": "Text to find with search_content"},
                "hours":       {"type": "NUMBER", "description": "Look-back window for recent files"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "cmd_control",
        "description": (
            "Runs CMD/terminal commands via natural language: disk space, processes, "
            "system info, network, find files, or anything in the command line."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":  {"type": "STRING", "description": "run | history"},
                "task":    {"type": "STRING", "description": "Natural language description of what to do"},
                "visible": {"type": "BOOLEAN", "description": "Open visible CMD window. Default: true"},
                "command": {"type": "STRING", "description": "Optional: exact command if already known"},
                "shell":   {"type": "STRING", "description": "cmd | powershell"},
                "cwd":     {"type": "STRING", "description": "Validated working directory"},
                "timeout": {"type": "INTEGER", "description": "1-120 seconds (default 30)"},
                "dry_run": {"type": "BOOLEAN", "description": "Validate and show resolved command without executing"},
            },
            "required": ["task"]
        }
    },
    {
        "name": "desktop_control",
        "description": "Controls the desktop: wallpaper, organize, clean, list, stats.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "wallpaper | wallpaper_url | current_wallpaper | undo_wallpaper | previous_wallpaper | organize | clean | undo_organize | undo_clean | list | stats | task"},
                "path":   {"type": "STRING", "description": "Image path for wallpaper"},
                "url":    {"type": "STRING", "description": "Image URL for wallpaper_url"},
                "mode":   {"type": "STRING", "description": "by_type or by_date for organize"},
                "sort_by": {"type": "STRING", "description": "name | size | date | type for list"},
                "limit":   {"type": "INTEGER", "description": "Max entries for list"},
                "dry_run": {"type": "BOOLEAN", "description": "Preview organize/clean without moving files"},
                "id":      {"type": "STRING", "description": "Undo manifest id"},
                "task":   {"type": "STRING", "description": "Natural language desktop task"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "code_helper",
        "description": "Writes, edits, explains, runs, or builds code files.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":      {"type": "STRING", "description": "write | edit | explain | run | build | optimize | refactor | undo_edit | review | test | generate_tests | screen_debug | auto"},
                "description": {"type": "STRING", "description": "What the code should do or what change to make"},
                "language":    {"type": "STRING", "description": "Programming language (default: python)"},
                "output_path": {"type": "STRING", "description": "Where to save the file"},
                "file_path":   {"type": "STRING", "description": "Path to existing file for edit/explain/run/build"},
                "code":        {"type": "STRING", "description": "Raw code string for explain"},
                "args":        {"type": "STRING", "description": "CLI arguments for run/build"},
                "timeout":     {"type": "INTEGER", "description": "Execution timeout in seconds (default: 30)"},
                "dry_run":     {"type": "BOOLEAN", "description": "Preview edits as a unified diff without writing"},
                "instruction": {"type": "STRING", "description": "Instruction for refactor/edit"},
                "save":        {"type": "BOOLEAN", "description": "Save generated tests"},
                "run_tests":   {"type": "BOOLEAN", "description": "Run generated tests with pytest -q"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "dev_agent",
        "description": "Builds complete multi-file projects from scratch: plans, writes files, installs deps, opens VSCode, runs and fixes errors.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":       {"type": "STRING", "description": "build | list_projects | run_project | fix_project"},
                "description":  {"type": "STRING", "description": "What the project should do"},
                "language":     {"type": "STRING", "description": "Programming language (default: python)"},
                "project_name": {"type": "STRING", "description": "Optional project folder name"},
                "timeout":      {"type": "INTEGER", "description": "Run timeout in seconds (default: 30)"},
                "open_editor":  {"type": "BOOLEAN", "description": "Open the project in VS Code (default true)"},
                "run_tests":    {"type": "BOOLEAN", "description": "Allow python -m pytest/unittest run commands"},
            },
            "required": []
        }
    },
    {
        "name": "agent_task",
        "description": (
            "Executes complex multi-step tasks requiring multiple different tools. "
            "Examples: 'research X and save to file', 'find and organize files'. "
            "DO NOT use for single commands. NEVER use for Steam/Epic — use game_updater."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "goal":     {"type": "STRING", "description": "Complete description of what to accomplish"},
                "priority": {"type": "STRING", "description": "low | normal | high (default: normal)"}
            },
            "required": ["goal"]
        }
    },
    {
        "name": "computer_control",
        "description": "Direct computer control: type, click, hotkeys, scroll, move mouse, screenshots, find elements on screen.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":      {"type": "STRING", "description": "type | smart_type | click | double_click | triple_click | middle_click | right_click | hotkey | press | scroll | move | hover | mouse_pos | drag | copy | paste | screenshot | wait | clear_field | focus_window | active_window | window_action | screen_find | screen_click | random_data | user_data"},
                "text":        {"type": "STRING", "description": "Text to type or paste"},
                "x":           {"type": "INTEGER", "description": "X coordinate"},
                "y":           {"type": "INTEGER", "description": "Y coordinate"},
                "keys":        {"type": "STRING", "description": "Key combination e.g. 'ctrl+c'"},
                "key":         {"type": "STRING", "description": "Single key e.g. 'enter'"},
                "direction":   {"type": "STRING", "description": "up | down | left | right"},
                "amount":      {"type": "INTEGER", "description": "Scroll amount (default: 3)"},
                "seconds":     {"type": "NUMBER",  "description": "Seconds to wait"},
                "title":       {"type": "STRING",  "description": "Window title for focus_window"},
                "description": {"type": "STRING",  "description": "Element description for screen_find/screen_click"},
                "type":        {"type": "STRING",  "description": "Data type for random_data"},
                "field":       {"type": "STRING",  "description": "Field for user_data: name|email|city"},
                "clear_first": {"type": "BOOLEAN", "description": "Clear field before typing (default: true)"},
                "duration":    {"type": "NUMBER",  "description": "Move/drag duration in seconds (0-5)"},
                "locale":      {"type": "STRING",  "description": "Optional locale for random_data, e.g. IN"},
                "mode":        {"type": "STRING",  "description": "window_action: minimize|maximize|restore|close|focus"},
                "path":        {"type": "STRING",  "description": "Save path for screenshot"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "game_updater",
        "description": (
            "THE ONLY tool for ANY Steam or Epic Games request. "
            "Use for: installing, downloading, updating games, listing installed games, "
            "checking download status, scheduling updates. "
            "ALWAYS call directly for any Steam/Epic/game request. "
            "NEVER use agent_task, browser_control, or web_search for Steam/Epic."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":    {"type": "STRING",  "description": "update | install | launch | largest | close_game | list | download_status | schedule | cancel_schedule | schedule_status | cancel_shutdown (default: update)"},
                "platform":  {"type": "STRING",  "description": "steam | epic | both (default: both)"},
                "game_name": {"type": "STRING",  "description": "Game name (partial match supported)"},
                "app_id":    {"type": "STRING",  "description": "Steam AppID for install (optional)"},
                "hour":      {"type": "INTEGER", "description": "Hour for scheduled update 0-23 (default: 3)"},
                "minute":    {"type": "INTEGER", "description": "Minute for scheduled update 0-59 (default: 0)"},
                "shutdown_when_done": {"type": "BOOLEAN", "description": "Shut down PC when download finishes"},
            },
            "required": []
        }
    },
    {
        "name": "flight_finder",
        "description": "Searches Google Flights and speaks the best options.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "origin":      {"type": "STRING",  "description": "Departure city or airport code"},
                "destination": {"type": "STRING",  "description": "Arrival city or airport code"},
                "date":        {"type": "STRING",  "description": "Departure date (any format)"},
                "return_date": {"type": "STRING",  "description": "Return date for round trips"},
                "passengers":  {"type": "INTEGER", "description": "Number of passengers (default: 1)"},
                "cabin":       {"type": "STRING",  "description": "economy | premium | business | first"},
                "currency":    {"type": "STRING",  "description": "Currency code (default INR)"},
                "non_stop":    {"type": "BOOLEAN", "description": "Only non-stop flights"},
                "max_stops":   {"type": "INTEGER", "description": "Maximum number of stops"},
                "sort_by":     {"type": "STRING",  "description": "price | duration"},
                "save":        {"type": "BOOLEAN", "description": "Save results to Notepad"},
            },
            "required": ["origin", "destination", "date"]
        }
    },
    {
        "name": "system_status",
        "description": (
            "Reports real-time system telemetry: battery, CPU, RAM/swap, disk, network, "
            "top processes, GPU, temperature, uptime and hardware specs. "
            "Use for questions about system health, performance, battery, Wi-Fi, storage, "
            "graphics, thermals, or what is running on the computer."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "focus": {
                    "type": "STRING",
                    "description": (
                        "overview | battery | cpu | memory | disk | network | "
                        "processes | gpu | temperature | uptime | hardware (default overview)"
                    ),
                },
                "format": {
                    "type": "STRING",
                    "description": "brief (voice-ready) | detailed | json (default brief)",
                },
                "sort_by":     {"type": "STRING", "description": "memory (default) or cpu for top processes"},
                "limit":       {"type": "INTEGER", "description": "Top-process count 1-20 (default 5)"},
                "fresh":       {"type": "BOOLEAN", "description": "Bypass the 3-second snapshot cache"}
            },
            "required": []
        }
    },
    {
        "name": "set_mode",
        "description": (
            "Sets Friday's conversation mode/persona. "
            "Use when the user says things like: "
            "'girlfriend mode', 'normal mode', 'crazy friend', 'butler mode', "
            "'engaging mode', 'switch your mode', 'o'zgartir'. "
            "This persists across sessions. Modes: "
            "normal | girlfriend | crazy_friend | butler | friend | casual."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "mode": {
                    "type": "STRING",
                    "description": "One of: normal | girlfriend | crazy_friend | butler | friend | casual"
                }
            },
            "required": ["mode"]
        }
    },
    {
        "name": "set_voice",
        "description": (
            "Changes Friday's speaking voice (Gemini prebuilt voices). "
            "Use when the user asks to change/switch the voice, or says "
            "'ovozni o'zgartir', 'boshqa ovoz', 'speak with a male voice', "
            "'sounds too robotic'. This persists across sessions and takes "
            "effect shortly. Available voices: "
            + ", ".join(VOICE_NAMES) + "."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "voice": {
                    "type": "STRING",
                    "description": "One of: " + " | ".join(VOICE_NAMES)
                }
            },
            "required": ["voice"]
        }
    },
    {
        "name": "set_mood",
        "description": (
            "Sets Friday's mood/energy within the current mode. "
            "Use when the user asks for calmer, more playful, more romantic, or stricter tone. "
            "This persists across sessions."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "mood": {
                    "type": "STRING",
                    "description": "One of: calm | playful | romantic | strict"
                }
            },
            "required": ["mood"]
        }
    },
    {
        "name": "save_memory",
        "description": (
            "Save an important personal fact about the user to long-term memory. "
            "Call this silently whenever the user reveals something worth remembering: "
            "name, age, city, job, preferences, hobbies, relationships, projects, or future plans. "
            "Do NOT call for: weather, reminders, searches, or one-time commands. "
            "Do NOT announce that you are saving — just call it silently. "
            "Values must be in English regardless of the conversation language."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "category": {
                    "type": "STRING",
                    "description": (
                        "identity — name, age, birthday, city, job, language, nationality | "
                        "preferences — favorite food/color/music/film/game/sport, hobbies | "
                        "projects — active projects, goals, things being built | "
                        "relationships — friends, family, partner, colleagues | "
                        "wishes — future plans, things to buy, travel dreams | "
                        "notes — habits, schedule, anything else worth remembering"
                    )
                },
                "key":   {"type": "STRING", "description": "Short snake_case key (e.g. name, favorite_food, sister_name)"},
                "value": {"type": "STRING", "description": "Concise value in English (e.g. Alex, pizza, older sister)"},
            },
            "required": ["category", "key", "value"]
        }
    },
    {
        "name": "recall_memory",
        "description": (
            "Search long-term memory for a stored fact about the user. "
            "Use when the user asks 'do you remember...', 'what do you know about...', "
            "'what's my favorite...', or when you need a saved detail mid-conversation "
            "(name, preferences, projects, people). Returns what you know."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query":    {"type": "STRING", "description": "What to look for (e.g. 'favorite food', 'sister', 'project')"},
                "category": {"type": "STRING", "description": "Optional: identity | preferences | projects | relationships | wishes | notes"}
            },
            "required": ["query"]
        }
    },
    {
        "name": "forget_memory",
        "description": (
            "Delete a specific fact from long-term memory. "
            "Use when the user asks to forget/remove something they told you, "
            "e.g. 'forget that I like X', 'remove my name from memory'."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "key":      {"type": "STRING", "description": "The key to remove (e.g. 'name', 'favorite_food', 'sister_name')"},
                "category": {"type": "STRING", "description": "Category containing the key: identity | preferences | projects | relationships | wishes | notes (default notes)"}
            },
            "required": ["key"]
        }
    },
    {
        "name": "clear_memory",
        "description": (
            "Clear all long-term memory, or just one category. "
            "Use when the user asks to clear/reset memory, e.g. 'forget everything'."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "category": {"type": "STRING", "description": "Optional: only clear this category (identity | preferences | projects | relationships | wishes | notes). Empty = clear everything."}
            },
            "required": []
        }
    },
    {
        "name": "task_manager",
        "description": (
            "Manage FRIDAY background agent tasks AND OS processes. Check "
            "'how is my task going?', cancel tasks, summarize activity, list "
            "top CPU/RAM processes, find a process, or end a process by name/PID. "
            "Process killing requires user confirmation."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {
                    "type": "STRING",
                    "description": (
                        "list | status | cancel | summary | processes | "
                        "find_process | kill"
                    ),
                },
                "task_id":        {"type": "STRING", "description": "Task ID, or 'latest'/'all'"},
                "status_filter":  {"type": "STRING", "description": "pending | running | completed | failed | cancelled"},
                "limit":          {"type": "INTEGER", "description": "Result count (tasks 1-50, processes 1-30)"},
                "process":        {"type": "STRING", "description": "Process name for find_process/kill"},
                "name":           {"type": "STRING", "description": "Alias for process"},
                "pid":            {"type": "INTEGER", "description": "Exact process PID"},
                "sort_by":        {"type": "STRING", "description": "memory (default) or cpu"},
                "all_matches":    {"type": "BOOLEAN", "description": "Allow killing all ambiguous name matches"},
                "force":          {"type": "BOOLEAN", "description": "Escalate to kill after graceful terminate (default true)"}
            },
            "required": []
        }
    },
    {
        "name": "clipboard",
        "description": (
            "Manage the system clipboard: read what's copied, copy text, paste it, "
            "clear it, or recall recent copied items. "
            "Use for 'copy that to clipboard', 'what's on my clipboard?', 'paste it'."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "get | set | paste | clear | history | copy_last | copy_index | restore | pin | unpin | pinned | search | append | transform | info | stats | formats | get_files | save_image"},
                "text":   {"type": "STRING", "description": "Text for set/copy/pin/search/append/transform"},
                "index":  {"type": "INTEGER", "description": "1-based history index"},
                "limit":  {"type": "INTEGER", "description": "History limit 1-50"},
                "query":  {"type": "STRING", "description": "Search term"},
                "transform": {"type": "STRING", "description": "upper | lower | title | strip | trim_lines | clean_whitespace | dedupe_lines | sort_lines | json_pretty | json_minify | url_encode | url_decode | word_count"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "vision_gesture",
        "description": (
            "Full-body computer vision using the camera. Free, local, no AI API. "
            "Modes: gesture (debounced hand gestures), air_mouse (1€-filtered cursor, "
            "pinch click/drag, middle-pinch right click), volume (depth-normalized), "
            "motion (adjustable sensitivity), posture, objects, focus (away alerts). "
            "One-shots: face_count, qr, ocr, background_remove, describe, vqa, "
            "register_face, identify_face, multimodal, snapshot."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {
                    "type": "STRING",
                    "description": (
                        "start | stop | mode | record_start | record_stop | face_count | "
                        "qr | ocr | background_remove | describe | vqa | register_face | "
                        "identify_face | multimodal | snapshot | status"
                    ),
                },
                "mode": {"type": "STRING", "description": "gesture | air_mouse | volume | motion | posture | objects | focus"},
                "text": {"type": "STRING", "description": "Optional question or profile name"},
                "name": {"type": "STRING", "description": "Face profile name"},
                "sensitivity": {"type": "NUMBER", "description": "Motion threshold 0.001-1.0 (default 0.025)"},
                "grace": {"type": "NUMBER", "description": "Focus away grace window in seconds (default 10)"}
            },
            "required": []
        }
    },
    {
        "name": "notify",
        "description": (
            "Sends a Windows toast notification popup (title + message). "
            "Use when the user asks to notify/alert me at a moment, pop a notification, "
            "or remind me with a popup, e.g. 'notify me when the download finishes'."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":  {"type": "STRING", "description": "send | history | clear_history (default: send)"},
                "message": {"type": "STRING", "description": "The notification message text"},
                "title":   {"type": "STRING", "description": "Optional title (default: Friday)"},
                "duration":{"type": "STRING", "description": "short | long"},
                "sound":   {"type": "STRING", "description": "default | none | alarm | reminder"},
                "url":     {"type": "STRING", "description": "Optional http(s) link for the toast"},
                "force":   {"type": "BOOLEAN", "description": "Bypass 30-second duplicate suppression"}
            },
            "required": []
        }
    },
    {
        "name": "daily_briefing",
        "description": (
            "Morning briefing: today's date/time, weather for the user's city, "
            "key facts remembered about them, and system status. "
            "Use when the user says 'good morning', 'daily briefing', 'brief me', "
            "or asks what's going on today."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "city": {"type": "STRING", "description": "Optional city for weather (defaults to saved memory)"},
                "sections": {"type": "STRING", "description": "Optional comma-separated filter: weather,calendar,email,reminders,tasks,system,memory,news"},
                "news": {"type": "BOOLEAN", "description": "Opt-in news headlines section"},
                "detailed": {"type": "BOOLEAN", "description": "Return the detailed digest instead of short spoken text"}
            },
            "required": []
        }
    },
    {
        "name": "schedule",
        "description": (
            "Sets a timed in-app action that fires after a number of seconds. "
            "When it fires, Friday speaks the message and displays a notification. "
            "Also lists and cancels pending schedules. "
            "Use for countdowns, 'remind me in X minutes', timers, or delayed tasks."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":  {"type": "STRING", "description": "set | list | cancel (default: list)"},
                "seconds": {"type": "INTEGER", "description": "Delay in seconds (set only, min 10)"},
                "message": {"type": "STRING", "description": "What to say/notify when it fires"},
                "id":      {"type": "INTEGER", "description": "Schedule id to cancel"}
            },
            "required": []
        }
    },
    {
        "name": "wake_word",
        "description": (
            "Controls and creates the hands-free wake word listener ('Hey Friday'). "
            "When active, Friday sleeps until the wake word is said, then listens. "
            "Whenever the user says 'open wake word setup', 'set up the wake word', "
            "'record and train the wake word', or 'create a wake word', call "
            "action='setup' immediately: it records guided samples with a beep and "
            "quiet-take retry, trains the classifier and activates the listener in "
            "one step. Use action='test' for a live confidence check, "
            "action='list_clips' to inspect recordings and action='reset' to start "
            "fresh. Use action='start' when the user says 'activate wake word' or "
            "'listen for hey friday'. When hands-free mode is on, Friday sleeps "
            "until 'Hey Friday' is spoken and returns to standby after the "
            "configurable idle timeout. Use action='sleep' or 'standby' when the "
            "user says 'go to sleep' or 'go to standby', and action='stop' to "
            "leave hands-free mode."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {
                    "type": "STRING",
                    "description": (
                        "setup | test | list_clips | reset | start | stop | sleep | "
                        "standby | set_idle_timeout | set_barge_in_mode | status | "
                        "record | train | pause | resume | set_threshold | devices | "
                        "diagnostics (default: status). Use 'setup' for any request to "
                        "set up, create, record or train the wake word."
                    ),
                },
                "phrase":    {"type": "STRING", "description": "Custom wake phrase for setup/record (default: 'Hey Friday')"},
                "positives": {"type": "INTEGER", "description": "Positive takes to record for setup (default: 5)"},
                "negatives": {"type": "INTEGER", "description": "Background clips to record for setup (default: 3)"},
                "clips":     {"type": "INTEGER", "description": "Number of clips to record for 'record' (default: 5)"},
                "seconds":   {"type": "INTEGER", "description": "Length of each recorded clip in seconds (default: 2)"},
                "auto_train": {"type": "BOOLEAN", "description": "When true, 'record' also trains and activates the model"},
                "threshold": {"type": "NUMBER", "description": "Detection threshold 0.1-0.99 for set_threshold"},
                "cooldown":  {"type": "NUMBER", "description": "Post-trigger cooldown in seconds"},
                "idle_timeout": {"type": "NUMBER", "description": (
                    "Seconds of inactivity before returning to standby (5-120, default 15)")},
                "barge_in_mode": {"type": "STRING", "description": (
                    "How to handle interruption while Friday speaks: wake_word "
                    "(default, only 'Hey Friday' interrupts), open_mic (direct "
                    "barge-in for headphone users), disabled (no interruption)")},
                "device":    {"type": "INTEGER", "description": "Optional microphone device index"},
            },
            "required": []
        }
    },
    {
        "name": "create_presentation",
        "description": (
            "Generates a PowerPoint (.pptx) file from a simple request and saves it "
            "to Documents/Friday. Use for 'make me a presentation about X', "
            "'create slides about Y'. Pass the topic as title and the slides with "
            "their bullet points. After creating, tell the user where it was saved."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "title": {
                    "type": "STRING",
                    "description": "Presentation title / topic"
                },
                "filename": {
                    "type": "STRING",
                    "description": "Optional file name without extension (defaults to title)"
                },
                "subtitle": {
                    "type": "STRING",
                    "description": "Optional subtitle for the title slide"
                },
                "slides": {
                    "type": "ARRAY",
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "title":   {"type": "STRING", "description": "Slide heading"},
                            "bullets": {"type": "ARRAY", "items": {"type": "STRING"}, "description": "Bullet points for the slide"}
                        },
                        "required": ["title"]
                    },
                    "description": "List of slides, each with a title and bullet points"
                }
            },
            "required": ["title"]
        }
    },
    {
        "name": "create_spreadsheet",
        "description": (
            "Creates an Excel (.xlsx) spreadsheet with headers and data rows and saves it "
            "to Documents/Friday. Use for 'make a spreadsheet of ...', "
            "'create a table with columns ... and these values'. "
            "After creating, tell the user where it was saved."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "filename":  {"type": "STRING", "description": "File name without extension"},
                "sheet_name": {"type": "STRING", "description": "Optional sheet name (default: Sheet1)"},
                "sheets": {
                    "type": "ARRAY",
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "name": {"type": "STRING"},
                            "headers": {"type": "ARRAY", "items": {"type": "STRING"}},
                            "rows": {"type": "ARRAY", "items": {"type": "ARRAY", "items": {"type": "STRING"}}},
                            "summary": {"type": "ARRAY", "items": {"type": "STRING"}},
                        },
                    },
                    "description": "Optional multiple sheets: [{name, headers, rows}]",
                },
                "summary":   {"type": "ARRAY", "items": {"type": "STRING"}, "description": "Optional bold summary row (formulas supported)"},
                "headers":   {"type": "ARRAY", "items": {"type": "STRING"}, "description": "Column headers"},
                "rows":      {"type": "ARRAY", "items": {"type": "ARRAY", "items": {"type": "STRING"}}, "description": "Data rows; each row is an array of cell values"}
            },
            "required": ["filename"]
        }
    },
    {
        "name": "smart_home_control",
        "description": (
            "Controls smart home devices registered in config/smart_home.json (Home Assistant, "
            "webhook or simulated). Actions: turn_on, turn_off, toggle, set_level, "
            "set_temperature, set_color, open, close, lock, unlock, activate, status, "
            "health, discover. Use for 'turn on the bedroom lights', 'set brightness to 50', "
            "'set the AC to 24', 'what devices are available'."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "turn_on | turn_off | toggle | set_level | set_temperature | set_color | open | close | lock | unlock | activate | status | health | discover"},
                "device": {"type": "STRING", "description": "Device name/id, room, or group such as 'bedroom lights'"},
                "value":  {"type": "NUMBER", "description": "Level, percent, or temperature"},
                "room": {"type": "STRING", "description": "Restrict control to a room/area"},
                "color": {"type": "STRING", "description": "Named colour or #RRGGBB"},
                "temperature": {"type": "NUMBER", "description": "Target temperature"},
                "hvac_mode": {"type": "STRING", "description": "heat | cool | auto | off"},
                "domain": {"type": "STRING", "description": "Filter discovery/control by HA domain"},
                "query": {"type": "STRING", "description": "Filter discovery results"}
            },
            "required": []
        }
    },
    {
        "name": "gmail",
        "description": (
            "Full Gmail automation: send, read, search, read_message, draft, "
            "threaded reply, mark read/unread, unread_count and trash. Uses "
            "Google OAuth when authorized, otherwise a Gmail app password "
            "(gmail_user + gmail_app_password in config/api_keys.json)."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":     {"type": "STRING", "description": "send | read | search | read_message | draft | reply | mark_read | mark_unread | unread_count | trash (default: send)"},
                "to":         {"type": "STRING", "description": "Recipient email address"},
                "subject":    {"type": "STRING", "description": "Email subject"},
                "body":       {"type": "STRING", "description": "Email body text"},
                "cc":         {"type": "STRING", "description": "CC addresses (comma separated)"},
                "bcc":        {"type": "STRING", "description": "BCC addresses (comma separated)"},
                "attachments":{"type": "ARRAY", "items": {"type": "STRING"}, "description": "Local file paths to attach"},
                "html":       {"type": "STRING", "description": "Optional HTML body"},
                "message_id": {"type": "STRING", "description": "Message id for read_message/reply/mark/trash"},
                "query":      {"type": "STRING", "description": "Gmail search query"},
                "limit":      {"type": "INTEGER", "description": "Recent email count (default 5)"}
            },
            "required": []
        }
    },
    {
        "name": "read_pdf",
        "description": (
            "Reads a PDF file and shows a preview of its content (page count and "
            "opening text). Give the file name or path, e.g. 'manual.pdf' or "
            "'C:\\Users\\you\\Documents\\manual.pdf'. Use for 'open/read the PDF', "
            "'what is in this document'."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "path": {"type": "STRING", "description": "PDF file name or full path"},
                "action": {"type": "STRING", "description": "preview | summary | search | metadata | pages (default: preview)"},
                "pages": {"type": "STRING", "description": "e.g. '1-3', '5', '1, 3-4'"},
                "layout": {"type": "BOOLEAN", "description": "Use layout-preserving text extraction"},
                "visual": {"type": "BOOLEAN", "description": "Send the PDF to Gemini for visual reading"},
                "password": {"type": "STRING", "description": "Password for encrypted PDFs"},
                "query": {"type": "STRING", "description": "Search term for action=search"}
            },
            "required": ["path"]
        }
    },
    {
        "name": "pdf_qa",
        "description": (
            "Answers a question about the contents of a PDF file. Finds the "
            "relevant parts of the document and answers from them. Use for "
            "'what does the PDF say about X', 'summarize this document', "
            "'find Y in the manual'."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "path":     {"type": "STRING", "description": "PDF file name or full path"},
                "question": {"type": "STRING", "description": "Question about the document's content"},
                "pages":    {"type": "STRING", "description": "Only these pages, e.g. '2-5'"},
                "layout":   {"type": "BOOLEAN", "description": "Use layout-preserving extraction"},
                "visual":   {"type": "BOOLEAN", "description": "Read scanned pages with Gemini vision"},
                "password": {"type": "STRING", "description": "Password for encrypted PDFs"}
            },
            "required": ["path", "question"]
        }
    },
    {
        "name": "autostart",
        "description": (
            "Controls whether Friday starts automatically at Windows login. "
            "Actions: status | enable | disable. 'enable' registers Friday in "
            "the startup list. Use for 'start at login', 'run on startup', 'open automatically'."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "status | enable | disable | repair | update (default: status)"},
                "delay_seconds": {"type": "INTEGER", "description": "Optional login delay, 0-300 seconds; positive values use Task Scheduler on Windows"},
                "method": {"type": "STRING", "description": "auto | registry | task_scheduler (Windows)"},
                "minimized": {"type": "BOOLEAN", "description": "Start FRIDAY minimized/hidden where supported"}
            },
            "required": []
        }
    },
    {
        "name": "vision_click",
        "description": (
            "Click anywhere on screen by describing it, using Gemini spatial "
            "grounding. Supports left/double/triple/right/middle clicks, hover, "
            "multi-monitor and DPI-aware coordinates, typing after a click, and "
            "coordinate-only reporting."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "target":      {"type": "STRING", "description": "What to click, in plain words"},
                "click":       {"type": "STRING", "description": "left | double | triple | right | middle | hover"},
                "button":      {"type": "STRING", "description": "Alias for click"},
                "only_coords": {"type": "BOOLEAN", "description": "Return coordinates without clicking"},
                "monitor":     {"type": "INTEGER", "description": "0=virtual desktop, 1=primary (default), 2+=secondary"},
                "type_text":   {"type": "STRING", "description": "Text to type after clicking"},
                "press_enter": {"type": "BOOLEAN", "description": "Press Enter after typing"}
            },
            "required": ["target"]
        }
    },
    {
        "name": "monitor_alerts",
        "description": (
            "Sets PC monitoring alerts: warn when CPU, RAM, a disk (disk or "
            "disk:D), battery, temperature or a process exit crosses a "
            "threshold. Actions: list | add | remove | check | status | pause | "
            "resume | clear. Rules support sustained seconds and custom cooldown."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":    {"type": "STRING", "description": "list | add | remove | check | status | pause | resume | clear (default: list)"},
                "kind":      {"type": "STRING", "description": "cpu | ram | disk | disk:D | battery | temp | process_exit"},
                "threshold": {"type": "NUMBER", "description": "Percent threshold to trigger"},
                "above":     {"type": "BOOLEAN", "description": "True=alert above threshold, false=below. Default true."},
                "sustained": {"type": "NUMBER", "description": "Seconds the threshold must hold before alerting"},
                "cooldown":  {"type": "NUMBER", "description": "Seconds before this rule may fire again"},
                "message":   {"type": "STRING", "description": "Optional custom alert message"},
                "id":        {"type": "INTEGER", "description": "Alert id to remove"}
            },
            "required": []
        }
    },
    {
        "name": "pc_health",
        "description": (
            "PC Health Guardian: automatic proactive alerts for battery, disk "
            "space, RAM, CPU, temperature and backup reminders — works out of "
            "the box with smart defaults, no setup needed. "
            "Actions: status | report | enable | disable | check | backup | "
            "set | reset | snooze | unsnooze. Probes CPU/RAM/temperature with "
            "backoff, checks all fixed drives, and reports battery health and "
            "cycle count. Use for 'pc health report', 'battery health', "
            "'snooze alerts for 30 minutes', 'warn me about low disk'."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":  {"type": "STRING", "description": "status | report | enable | disable | check | backup | set | reset | snooze | unsnooze (default: status)"},
                "key":     {"type": "STRING", "description": "Setting for 'set': battery_low | battery_full_plugged | disk_min_free_gb | ram_high | cpu_high | temp_high | backup_days | cooldown | sustained_seconds"},
                "value":   {"type": "NUMBER", "description": "New numeric value for 'set'"},
                "minutes": {"type": "NUMBER", "description": "Snooze duration in minutes"}
            },
            "required": []
        }
    },
    {
        "name": "read_document",
        "description": (
            "Reads any local document or web page and shows a preview: PDF, TXT, "
            "Markdown, HTML, Word (.docx), CSV, Excel, PowerPoint, or a website "
            "URL. Use for 'read this document', 'what is in the file', "
            "'show me that page'."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "source": {"type": "STRING", "description": "File name, full path, or URL"},
                "action": {"type": "STRING", "description": "preview | summary | search | stats"},
                "query":  {"type": "STRING", "description": "Search term for action=search"},
                "fresh":  {"type": "BOOLEAN", "description": "Bypass the extraction cache"}
            },
            "required": ["source"]
        }
    },
    {
        "name": "document_qa",
        "description": (
            "Answers questions about the content of ANY document or web page: "
            "PDF, Word, TXT, Markdown, HTML, Excel, PowerPoint or a website URL. "
            "Finds the relevant parts and answers from them. Use for "
            "'summarize this document', 'what does the file say about X', "
            "'what is on this website about Y'."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "source":   {"type": "STRING", "description": "File name, full path, or URL"},
                "question": {"type": "STRING", "description": "Question about the content"}
            },
            "required": ["source", "question"]
        }
    },
    {
        "name": "email_watch",
        "description": (
            "Turns on or off an automatic watcher that alerts the user as soon "
            "as new mail arrives in Gmail (speaks + desktop notification). "
            "Works with Google OAuth or IMAP, supports sender/subject/unread "
            "filters and seeds a watermark on first enable. "
            "Actions: enable | disable | status | pause | resume."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "enable | disable | status | pause | resume (default: status)"},
                "sender": {"type": "STRING", "description": "Only alert for mail from this address"},
                "subject":{"type": "STRING", "description": "Only alert for subjects containing this text"},
                "unread_only": {"type": "BOOLEAN", "description": "Only alert for unread mail"}
            },
            "required": []
        }
    },
    {
        "name": "translate",
        "description": (
            "Translate, detect languages, transliterate, explain grammar, translate "
            "clipboard content, or batch-translate a list of texts. Use for "
            "'translate this into Russian', 'detect the language', 'romanize this', "
            "'translate what's on my clipboard'."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "translate | detect | transliterate | explain | clipboard | batch"},
                "text":   {"type": "STRING", "description": "Text to translate (or use_clipboard=true)"},
                "texts":  {"type": "ARRAY", "items": {"type": "STRING"}, "description": "Texts for batch mode"},
                "to":     {"type": "STRING", "description": "Target language or code (default English)"},
                "from":   {"type": "STRING", "description": "Optional source language or code"},
                "tone":   {"type": "STRING", "description": "natural | formal | casual | literal | business"},
                "copy":   {"type": "BOOLEAN", "description": "Copy clipboard translation result back"},
                "use_clipboard": {"type": "BOOLEAN", "description": "Read source text from clipboard"},
                "no_cache": {"type": "BOOLEAN", "description": "Bypass the 10-minute translation cache"}
            },
            "required": []
        }
    },
    {
        "name": "media_control",
        "description": (
            "Controls whatever music or video is playing (Spotify, YouTube, "
            "VLC, media players): play/pause, next, previous, volume up/down, "
            "mute. Uses native SendInput media keys on Windows (no hook) with "
            "keyboard/OS fallbacks. Actions: play, pause, toggle, next, prev, "
            "volume_up/down, volume_set, mute, status, now_playing."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "play | pause | toggle | next | prev | volume_up | volume_down | volume_set | mute | status | now_playing (default: toggle)"},
                "volume": {"type": "NUMBER", "description": "Target volume 0-100 for volume_set"},
                "steps":  {"type": "INTEGER", "description": "How many times to press the key"}
            },
            "required": []
        }
    },
    {
        "name": "api_add_key",
        "description": (
            "Adds a NEW Gemini API key to the rotation pool. Use when the "
            "current key(s) hit their daily quota (the AI says the limit is "
            "exhausted). The user pastes a new key starting with 'AIza...'. "
            "Old keys are kept and reused automatically after their quota "
            "resets. Use for 'yangi api key qoshish', 'add api key AIza...', "
            "'key qo'sh'."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "key": {"type": "STRING", "description": "The new Gemini API key, starts with AIza"}
            },
            "required": ["key"]
        }
    },
    {
        "name": "google_auth",
        "description": (
            "Starts Google Desktop OAuth in the user's browser using a local "
            "loopback callback and PKCE S256. Complete consent in the opened "
            "browser tab; FRIDAY saves the Workspace token in the background. "
            "Use when Google Calendar/Drive/Gmail need connecting."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {},
            "required": []
        }
    },
    {
        "name": "google_auth_status",
        "description": (
            "Reports whether Google is authorized (and which Gmail account), "
            "or whether the local browser sign-in callback is still pending."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {},
            "required": []
        }
    },
    {
        "name": "calendar",
        "description": (
            "Google Calendar operations: list upcoming events, add a new "
            "event, delete an event. Use for 'what's on my calendar', 'add an "
            "event tomorrow at 3pm', 'dushanba 10da uchrashuv qo'y', 'delete "
            "the dentist appointment'."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":      {"type": "STRING", "description": "list | today | tomorrow | week | search | add | update | reschedule | delete | free_busy | find_slot | calendars"},
                "summary":     {"type": "STRING", "description": "Event title (for add/delete)"},
                "title":       {"type": "STRING", "description": "Alias for summary"},
                "query":       {"type": "STRING", "description": "Search term or free/busy range query"},
                "start":       {"type": "STRING", "description": "Start 'YYYY-MM-DD HH:MM' or 'HH:MM' (for add)"},
                "end":         {"type": "STRING", "description": "End time, same format (for add)"},
                "description": {"type": "STRING", "description": "Optional details (for add)"},
                "event_id":    {"type": "STRING", "description": "Event id (for delete)"},
                "max_results": {"type": "INTEGER", "description": "How many events to list (1-50, default 10)"},
                "duration_minutes": {"type": "INTEGER", "description": "Event/slot duration (5-1440)"},
                "all_day":     {"type": "BOOLEAN", "description": "Create an all-day event"},
                "attendees":   {"type": "STRING", "description": "Comma-separated email addresses"},
                "recurrence":  {"type": "STRING", "description": "daily | weekly | monthly | weekdays"},
                "conference":  {"type": "BOOLEAN", "description": "Create a Google Meet link"},
                "reminder_minutes": {"type": "INTEGER", "description": "Popup reminder override"},
                "allow_overlap": {"type": "BOOLEAN", "description": "Create despite detected conflicts"},
                "force":       {"type": "BOOLEAN", "description": "Force update/delete/create despite conflicts"},
                "calendar_id": {"type": "STRING", "description": "Calendar id (default primary)"}
            },
            "required": []
        }
    },
    {
        "name": "drive",
        "description": (
            "Google Drive operations: list, search, read (Docs/Sheets/Slides/"
            "PDF/text), info, upload inline or local, download into "
            "Downloads/Friday, create_folder, trash/delete. Trashed files are "
            "always excluded from listings."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":     {"type": "STRING", "description": "list | search | read | info | upload | download | create_folder | trash (default: list)"},
                "query":      {"type": "STRING", "description": "Search query (for search)"},
                "file_id":    {"type": "STRING", "description": "File id (for read/info/download/trash)"},
                "name":       {"type": "STRING", "description": "File or folder name"},
                "content":    {"type": "STRING", "description": "Text content (for inline upload)"},
                "path":       {"type": "STRING", "description": "Local file path to upload"},
                "folder_id":  {"type": "STRING", "description": "Destination Drive folder id"},
                "max_results":{"type": "INTEGER", "description": "How many files to list (default 10)"}
            },
            "required": []
        }
    },
]

# ── Safety: inject a `confirm` flag into every tool that may be HIGH risk ────
# The model can pass confirm=true only after the user explicitly approves. The
# gate in _execute_tool/_dispatch_tool enforces this centrally (see safety.py).
for _decl in TOOL_DECLARATIONS:
    _name = _decl.get("name", "")
    if _name in {
        "cmd_control", "open_app", "desktop_control", "file_controller", "gmail",
        "task_manager", "code_helper", "game_updater",
        "computer_settings", "computer_control", "calendar", "drive",
        "smart_home_control", "browser_control", "send_message", "autostart",
    }:
        _decl.setdefault("parameters", {}).setdefault("properties", {})[
            "confirm"
        ] = {"type": "BOOLEAN",
             "description": ("Must be TRUE only after the user explicitly "
                             "approves this action.")}
        _decl.setdefault("parameters", {}).setdefault("properties", {})[
            "confirm_token"
        ] = {"type": "STRING",
             "description": ("One-time token from a blocked response "
                             "([token: ...]). Copy it exactly when re-invoking "
                             "after user approval.")}
        _decl.setdefault("parameters", {}).setdefault("properties", {})[
            "face_verify"
        ] = {"type": "BOOLEAN",
             "description": ("Optional: require local face identity verification "
                             "before executing this confirmed action.")}


def _build_realtime_input_config(types):
    """Conservative server-VAD config: low false-start sensitivity, 300 ms prefix.

    ``START_OF_ACTIVITY_INTERRUPTS`` is kept intentionally so that once the
    client-side wake gate releases the ring's post-wake audio, Gemini cancels
    the old response turn and begins the new one. Ambient audio cannot reach
    the server during playback because the client gates its mic frames closed.
    Every SDK field is probed defensively for older ``google-genai`` builds.
    """
    if types is None:
        return None
    config_cls = getattr(types, "RealtimeInputConfig", None)
    if config_cls is None:
        return None
    kwargs = {}
    aad_cls = getattr(types, "AutomaticActivityDetection", None)
    if aad_cls is not None:
        aad = {}
        start_cls = getattr(types, "StartSensitivity", None)
        if start_cls is not None and hasattr(start_cls, "START_SENSITIVITY_LOW"):
            aad["start_of_speech_sensitivity"] = start_cls.START_SENSITIVITY_LOW
        aad["prefix_padding_ms"] = 300
        try:
            kwargs["automatic_activity_detection"] = aad_cls(**aad)
        except TypeError:
            pass
    handling_cls = getattr(types, "ActivityHandling", None)
    if handling_cls is not None and hasattr(handling_cls, "START_OF_ACTIVITY_INTERRUPTS"):
        kwargs["activity_handling"] = handling_cls.START_OF_ACTIVITY_INTERRUPTS
    if not kwargs:
        return None
    try:
        return config_cls(**kwargs)
    except TypeError:
        return None


class FridayLive:

    def __init__(self, ui: FridayUI, enable_bluetooth: bool = False):
        self.ui             = ui
        self.session        = None
        self._session_generation = 0
        # Retain a bounded best-effort set of recent provider call IDs across
        # fresh Live sessions. Reused IDs are conservatively suppressed rather
        # than risking replay of a side-effecting tool.
        self._seen_tool_call_ids = OrderedDict()
        self.audio_in_queue = None
        self.out_queue      = None
        self._loop          = None
        self._send_lock     = None
        self._is_speaking   = False
        self._speaking_lock = threading.Lock()
        self._last_play_ts = 0.0
        self._turn_complete = False
        # Monotonic timestamp of the last chunk handed to the speaker. The
        # watchdog measures silence from *this*, not from the last chunk
        # that happened to arrive, so a stall inside a reply is detected.
        self._last_audio_write_ts = 0.0
        # Throttle for live mic-amplitude updates pushed to the Siri orb.
        self._last_mic_amp_ts = 0.0
        self._last_speaker_amp_ts = 0.0
        self._ready         = False
        self._phase         = PHASE_IDLE
        self._phase_lock    = threading.Lock()
        self._rolling_parts = []
        self._rolling_len   = 0
        self._roll_turns    = 0
        self._human_confirmed = False
        self._confirmation_lock = threading.Lock()
        self._pending_card_token = None
        self._approved_card_token = None
        self.loop_guard     = LoopGuard()
        self._tool_handlers = self._build_tool_handlers()
        self.ui.on_text_command = self._on_text_command
        self.ui.on_silent_change = self._on_silent_change
        self.enable_bluetooth = False
        self._schedules     = []
        self._sched_lock    = threading.Lock()
        # Strong refs for fire-and-forget tool tasks (see _receive_audio).
        self._background_tasks: set[asyncio.Task] = set()
        # Provider call ID -> background task, so a Live tool_call_cancellation
        # can drop a call that has not started instead of executing it late.
        self._pending_background_tools: dict[str, asyncio.Task] = {}

        # Voice barge-in gate state. Written by set_speaking (event-loop tasks)
        # and read/adapted by the PortAudio callback thread; guarded by its own
        # short-held lock that is never nested with _speaking_lock.
        self._barge_lock = threading.Lock()
        self._echo_ref = 0.0
        self._speech_started_at = 0.0
        self._echo_guard = _EchoGuard(self._barge_lock)
        self._interrupted_render_tail = False
        self._barge_preroll = deque(maxlen=BARGE_IN_PREROLL_FRAMES)
        self._last_barge_flush_preroll = False
        self._last_barge_log_ts = 0.0

        # Wake-word-gated barge-in state. Written by the wake callback thread
        # and the PortAudio callback, read by the event loop; every mutable
        # field is guarded by ``_barge_gate_lock`` (never nested with I/O).
        self._barge_gate_lock = threading.Lock()
        self._wake_ring = _WakeRingBuffer(WAKE_RING_SECONDS)
        self._barge_in_mode = DEFAULT_BARGE_IN_MODE
        self._wake_command_pending = False
        self._wake_turn_gated = False
        self._wake_gate_reason = ""
        self._unexpected_interruptions = 0
        self._post_tts_guard_until = 0.0
        self._wake_interrupt_cooldown_until = 0.0
        self._stale_playback_until = 0.0
        self._local_wake_interrupted = False
        self._wake_external_feed = False
        self._wake_voice_identity = WAKE_VOICE_IDENTITY_DEFAULT
        self._voice_matcher = None

        # Interruption lifecycle. Mutated only by the receive task: once the
        # provider reports `interrupted`, obsolete playback is invalidated and
        # audio of the cancelled turn is quarantined until its turn_complete.
        self._intake_quarantined = False
        self._interrupted_turn_pending = False
        self._active_response_open = False
        self._turn_already_completed = False
        self._interruption_at = 0.0
        self._playback_epoch = 0

        # Wake-word standby state. Kept separate from ``ui.muted`` so an
        # explicit mute never turns into "asleep" and vice versa.
        self._wake_lock = threading.RLock()
        self._wake_mode_active = False
        self._awake = True
        self._wake_engine = None
        self._standby_pending = None
        self._wake_autostart_done = False
        self._last_activity_ts = time.monotonic()
        self._wake_idle_timeout_s = 15.0
        try:
            from actions import wake_word as wake_module
            wake_module.configure_listeners(
                on_detect=self._on_wake_detect,
                on_state_change=self._on_wake_engine_state,
            )
            self._wake_idle_timeout_s = wake_module.get_idle_timeout()
            self._barge_in_mode = wake_module.get_barge_in_mode()
            self._arm_wake_external_feed()
        except Exception as exc:
            print(f"[WakeWord] Session hooks unavailable: {exc}")
        try:
            self.ui.on_wake_request = self._on_manual_wake_request
        except Exception:
            pass

    # ── hands-free standby lifecycle ────────────────────────────────────────

    def _get_wake_engine(self):
        """The engine that is actually detecting (custom matcher or service)."""
        try:
            from actions.wake_word import _pick_engine
            return _pick_engine()[1]
        except Exception:
            return None

    def _wake_engine_action(self, action: str) -> None:
        # With a shared mic stream, the session gates which frames reach the
        # detector instead of pausing the engine. Pausing here would silence
        # wake-word barge-in during playback.
        if action in ("pause", "resume") and getattr(self, "_wake_external_feed", False):
            return
        engine = getattr(self, "_wake_engine", None) or self._get_wake_engine()
        callback = getattr(engine, action, None)
        if callable(callback):
            try:
                callback()
            except Exception as exc:
                print(f"[WakeWord] {action} failed: {exc}")

    def _arm_wake_external_feed(self) -> bool:
        """Share FridayLive's single PortAudio input with the wake detector."""
        try:
            from actions import wake_word as wake_module
            _, engine = wake_module._pick_engine()
            enable = getattr(engine, "enable_external_feed", None)
            if not callable(enable):
                self._wake_external_feed = False
                return False
            wake_module.enable_external_feed(True)
            enable(True)
            self._wake_engine = engine
            self._wake_external_feed = True
            if wake_module._service is not engine:
                svc_enable = getattr(wake_module._service, "enable_external_feed", None)
                if callable(svc_enable):
                    svc_enable(True)
            return True
        except Exception:
            self._wake_external_feed = False
            return False

    def _set_wake_context(self, *, speaking: bool) -> None:
        """Apply stricter wake confidence/cooldown while FRIDAY is playing."""
        engine = getattr(self, "_wake_engine", None) or self._get_wake_engine()
        setter = getattr(engine, "set_context", None)
        if not callable(setter):
            return
        try:
            setter(speaking=speaking)
        except Exception as exc:
            print(f"[WakeWord] set_context failed: {exc}")

    def _wake_voice_allowed(self, samples_16k) -> bool:
        """Optional primary-user voice gate for wake-word interrupts.

        Fail-open when identity checking is disabled, no profiles are enrolled
        or the embedder is unavailable; fail-closed (reject) only when enrolled
        profiles exist and the speaker does not match.
        """
        if not self._wake_voice_identity or np is None:
            return True
        try:
            if self._voice_matcher is None:
                from vision.voice_identity import VoiceIdentityMatcher, VoiceProfileStore
                store = VoiceProfileStore(BASE_DIR / DEFAULT_VOICE_PROFILES_PATH)
                if not store.profiles:
                    return True
                self._voice_matcher = VoiceIdentityMatcher(store)
            from actions.friday_wake import _embed
            buf = getattr(self, "_voice_id_residual", None)
            if buf is None or buf.size == 0:
                buf = np.empty(0, dtype=np.int16)
            combined = np.concatenate((buf, np.asarray(samples_16k, dtype=np.int16)))
            usable = (len(combined) // 1280) * 1280
            if usable == 0:
                # A 64 ms PortAudio block is shorter than the 80 ms embedder
                # frame: pad to avoid delaying identity checks by 3+ blocks.
                sample = np.pad(combined, (0, 1280 - len(combined)))
                self._voice_id_residual = np.empty(0, dtype=np.int16)
                frames = [sample]
            else:
                self._voice_id_residual = combined[usable:].copy()
                frames = list(combined[:usable].reshape(-1, 1280))
            for frame in frames:
                embedding = _embed(frame)
                if embedding is None:
                    return True
                name, _score = self._voice_matcher.identify(embedding)
                if name is None:
                    return False
            return True
        except Exception:
            return True

    def _feed_wake_detector(self, samples_16k) -> bool:
        """Feed one AEC-cleaned frame into the local wake-word detector."""
        engine = getattr(self, "_wake_engine", None) or self._get_wake_engine()
        feed = getattr(engine, "feed_external", None)
        if not callable(feed):
            return False
        if not self._wake_voice_allowed(samples_16k):
            return False
        try:
            feed(np.asarray(samples_16k, dtype=np.int16))
            return True
        except Exception as exc:
            print(f"[WakeWord] feed_external failed: {exc}")
            return False

    def _wake_interrupt_eligible(self) -> bool:
        """True when a wake detection should cancel the turn and open the mic.

        Covers playback, tool execution / thinking, pending post-tool model
        generation and the short post-TTS echo guard.
        """
        now = time.monotonic()
        with self._barge_gate_lock:
            if now < self._wake_interrupt_cooldown_until:
                return False
            active = (self._is_speaking
                      or self._wake_turn_gated
                      or self._current_phase() in (
                          PHASE_SPEAKING, PHASE_THINKING, PHASE_WAKE_INTERRUPTING))
            return active or now < self._post_tts_guard_until

    def _wake_gate_closed(self, now: float | None = None) -> bool:
        """True when wake_word mode must feed ONLY the local wake detector."""
        if self._barge_in_mode != "wake_word":
            return False
        t = time.monotonic() if now is None else now
        with self._barge_gate_lock:
            if self._wake_turn_gated or t < self._post_tts_guard_until:
                return True
        if self._is_speaking:
            return True
        # PHASE_WAKE_INTERRUPTING is not a hold: the ring tail and the user's
        # same-breath command must flow to Live with zero clipped syllables.
        return self._current_phase() in (PHASE_SPEAKING, PHASE_THINKING)

    def _arm_wake_turn_gate(self, reason: str = "") -> None:
        """Close the Live mic gate for a response/tool turn (event-loop thread).

        Flushes any queued mic PCM so ambient room noise or newly started
        external audio (YouTube/browser) cannot collide with Gemini's response
        generation, and sends ``audio_stream_end`` to flush server-side VAD
        history. The local wake detector stays armed on AEC-cleaned frames.
        """
        if getattr(self, "_barge_in_mode", DEFAULT_BARGE_IN_MODE) != "wake_word":
            return
        gate_lock = getattr(self, "_barge_gate_lock", None)
        with gate_lock if gate_lock is not None else nullcontext():
            was_gated = getattr(self, "_wake_turn_gated", False)
            self._wake_turn_gated = True
            self._wake_gate_reason = reason
        dropped = 0
        try:
            dropped = self._flush_mic_queue()
        except Exception:
            pass
        if not was_gated or dropped:
            self._safe_put_control("audio_stream_end")

    def _disarm_wake_turn_gate(self) -> None:
        """Allow the mic gate to reopen once the active response turn is done."""
        gate_lock = getattr(self, "_barge_gate_lock", None)
        with gate_lock if gate_lock is not None else nullcontext():
            if not hasattr(self, "_wake_turn_gated"):
                return
            self._wake_turn_gated = False
            self._wake_gate_reason = ""

    def _unexpected_server_interruption(self) -> None:
        """Ignore an unprompted provider `interrupted` in wake_word mode.

        Strict client-side gating means the server should never hear a barge-in
        unless ``_accept_local_interruption`` armed one. Stray events caused by
        external speaker audio (e.g. YouTube) must not flush playback or reset
        turn state; instead re-assert the wake-only mic gate.
        """
        self._unexpected_interruptions += 1
        self._arm_wake_turn_gate("unexpected-server-interrupted")
        self.ui.write_log("SYS: Ignored stray server interruption (wake-word mode).")
        print(
            "[BargeIn] ⛔ Ignored unexpected server interruption — "
            "no local wake trigger; mic gate held closed"
        )

    async def _send_tool_response_clean(self, session, fn_responses, *, generation=None):
        """Flush stale mic PCM under ``_send_lock``, then submit tool results.

        Serialising with ``_send_realtime`` guarantees no in-flight mic frame
        can slip through after the drain and before the tool response.
        """
        send_lock = getattr(self, "_send_lock", None)
        lock_ctx = (send_lock if send_lock is not None
                    and hasattr(send_lock, "__aenter__") else nullcontext())
        async with lock_ctx:
            if (generation is not None
                    and getattr(self, "_session_generation", None) != generation):
                return
            if (getattr(self, "_barge_in_mode", DEFAULT_BARGE_IN_MODE) == "wake_word"
                    and hasattr(self, "_barge_gate_lock")):
                with self._barge_gate_lock:
                    self._wake_turn_gated = True
                    self._wake_gate_reason = "tool-response"
                    try:
                        dropped = self._flush_mic_queue()
                    except Exception:
                        dropped = 0
                    if dropped:
                        self._safe_put_control("audio_stream_end")
            # Keep the direct call in this frame so the tool-dispatch audit
            # contract can see it here.
            await session.send_tool_response(function_responses=fn_responses)

    def _stale_playback_active(self) -> bool:
        """True while in-flight audio of a locally cancelled turn must be dropped."""
        with self._barge_gate_lock:
            return time.monotonic() < self._stale_playback_until

    def _clear_stale_playback(self) -> None:
        with self._barge_gate_lock:
            self._stale_playback_until = 0.0

    def _flush_playback_queue(self) -> int:
        """Drain queued speaker PCM on the event loop (asyncio.Queue is not MT-safe)."""
        queue = self.audio_in_queue
        dropped = 0
        if queue is None:
            return 0
        try:
            while True:
                queue.get_nowait()
                dropped += 1
        except (asyncio.QueueEmpty, Exception):
            pass
        return dropped

    def _accept_local_interruption(self) -> None:
        """Immediately invalidate local playback when the wake word fires.

        Called from the wake callback thread: bumping ``_playback_epoch`` is
        atomic and seen by ``_play_audio`` before its next 40 ms slice write,
        while the ``asyncio.Queue`` drain is scheduled onto the event loop so
        no cross-thread queue mutation can occur. Unlike the provider-driven
        ``_accept_interruption``, this deliberately does NOT arm mic-intake
        quarantine: the ring tail and the user's new command must flow to
        Gemini without a gap.
        """
        now = time.monotonic()
        with self._barge_gate_lock:
            self._stale_playback_until = now + STALE_PLAYBACK_DROP_S
            self._local_wake_interrupted = True
            self._wake_command_pending = True
            self._wake_turn_gated = False
            self._wake_gate_reason = ""
            self._post_tts_guard_until = 0.0
            self._intake_quarantined = False
            self._interrupted_turn_pending = False
        self._playback_epoch += 1
        self._active_response_open = False
        self._turn_already_completed = False
        self._turn_complete = False
        loop = self._loop
        loop_running = getattr(loop, "is_running", None)
        if callable(loop_running) and loop_running():
            try:
                loop.call_soon_threadsafe(self._flush_playback_queue)
            except RuntimeError:
                pass
        else:
            self._flush_playback_queue()

    def _on_wake_interrupt(self) -> bool:
        """Wake word during playback/tool/pending generation: cancel and listen."""
        now = time.monotonic()
        with self._barge_gate_lock:
            if (now < self._wake_interrupt_cooldown_until
                    or self.ui.muted or _wake_recording_active()):
                return False
            self._wake_interrupt_cooldown_until = now + WAKE_INTERRUPT_COOLDOWN_S
        self._accept_local_interruption()
        if self._wake_mode_active:
            self._wake_up("wake-interrupt")
        self.set_speaking(False)
        self._set_phase(PHASE_WAKE_INTERRUPTING)
        self._note_activity()
        self.ui.write_log("SYS: Wake word — stopping playback, listening.")
        print("[BargeIn] ⚡ Wake-word interrupt accepted — playback flushed")
        return True

    def _note_activity(self) -> None:
        """Reset the auto-sleep countdown from any session activity signal."""
        if not self._wake_mode_active:
            return
        with self._wake_lock:
            self._last_activity_ts = time.monotonic()

    def _session_is_busy(self) -> bool:
        """True while sleeping would cut off speech, a tool or a card."""
        with self._speaking_lock:
            if self._is_speaking:
                return True
        queue = self.audio_in_queue
        if queue is not None:
            try:
                if not queue.empty():
                    return True
            except Exception:
                pass
        if self._current_phase() in (PHASE_THINKING, PHASE_SPEAKING):
            return True
        if self._background_tasks:
            return True
        if _wake_recording_active():
            return True
        with self._confirmation_lock:
            if self._pending_card_token is not None:
                return True
        return False

    def _ui_enter_standby(self) -> None:
        self.ui.set_standby(True)
        self.ui._dispatch(self.ui.bridge.setAmplitude, 0.0)

    def _ui_leave_standby(self) -> None:
        self.ui.set_standby(False)

    def _flush_mic_queue(self) -> int:
        """Drop queued mic PCM/control messages (event-loop thread only)."""
        queue = self.out_queue
        dropped = 0
        if queue is None:
            return 0
        try:
            while True:
                queue.get_nowait()
                dropped += 1
        except Exception:
            pass
        return dropped

    def _wake_up(self, reason: str = "manual") -> bool:
        """Standby → active: open the mic path and gate local re-triggers."""
        with self._wake_lock:
            was_asleep = self._wake_mode_active and not self._awake
            self._awake = True
            self._standby_pending = None
            self._last_activity_ts = time.monotonic()
        if not was_asleep:
            return False
        if self._barge_in_mode == "wake_word" and self._wake_external_feed:
            # Replay the ring's post-wake tail on the next open mic frame so a
            # standby "Hey Friday, <command>" is just as zero-clip as a barge-in.
            with self._barge_gate_lock:
                self._wake_command_pending = True
        # Pausing (not stopping) keeps the local listener warm but prevents a
        # second "Hey Friday" or Friday's own TTS from re-triggering mid-talk.
        # With a shared mic stream the router gates frames instead of pausing.
        self._wake_engine_action("pause")
        self._ui_leave_standby()
        self.ui.invoke()
        self.ui.write_log(f"SYS: Waking ({reason}) — listening.")
        return True

    def _enter_standby(self, reason: str = "manual", *, defer: bool = True) -> bool:
        """Active → standby: close the mic path, park the dock, re-arm wake."""
        with self._wake_lock:
            if not self._wake_mode_active:
                return False
            if defer and self._session_is_busy():
                self._standby_pending = reason
                self._last_activity_ts = time.monotonic()
                return False
            self._awake = False
            self._standby_pending = None
            self._last_activity_ts = time.monotonic()
        self._flush_mic_queue()
        self._wake_ring.clear()
        with self._barge_gate_lock:
            self._wake_command_pending = False
        self._ui_enter_standby()
        self._wake_engine_action("resume")
        self.ui.write_log("SYS: Returning to standby — say 'Hey Friday' to wake me.")
        return True

    def _request_standby(self, reason: str, *, defer: bool = True) -> bool:
        """Defer standby while a spoken acknowledgement / tool is still busy."""
        if defer and (
            self._session_is_busy()
            or time.monotonic() - self._last_activity_ts < WAKE_STANDBY_GRACE_S
        ):
            with self._wake_lock:
                self._standby_pending = reason
            return False
        return self._enter_standby(reason, defer=False)

    def _on_wake_engine_state(self, active: bool) -> None:
        """Engine start/stop (voice, tray, setup) synchronises standby mode."""
        active = bool(active)
        with self._wake_lock:
            was_active = self._wake_mode_active
            self._wake_mode_active = active
            if active:
                self._wake_engine = self._wake_engine or self._get_wake_engine()
            else:
                self._awake = True
                self._standby_pending = None
                self._last_activity_ts = time.monotonic()
        if active:
            self._arm_wake_external_feed()
            if not was_active:
                self.ui.write_log("SYS: Wake word active — standing by for 'Hey Friday'.")
            self._request_standby("wake-enabled")
        else:
            self._ui_leave_standby()
            self.ui.write_log("SYS: Wake word disabled — manual mode.")

    def _maybe_autostart_wake_word(self) -> None:
        """Boot with a trained model → local listener on, session in standby."""
        if self._wake_autostart_done:
            return
        self._wake_autostart_done = True
        if self._wake_mode_active:
            return
        try:
            from actions import wake_word as wake_module
            _name, engine = wake_module._pick_engine()
            if not getattr(engine, "available", False):
                return
            self._arm_wake_external_feed()
            with self._wake_lock:
                self._wake_engine = engine
            result = engine.start()
            ok = bool(getattr(engine, "_running", False)) or any(
                marker in str(result).lower() for marker in ("active", "already")
            )
            if ok:
                self._on_wake_engine_state(True)
                # Boot has no spoken acknowledgement to wait for: park the
                # dock in standby immediately rather than waiting for grace.
                if self._awake:
                    self._enter_standby("boot", defer=False)
        except Exception as exc:
            print(f"[WakeWord] Auto-start unavailable: {exc}")

    def _sync_ui_state(self) -> None:
        """Connect/reconnect must never wake a sleeping dock."""
        if self._wake_mode_active and not self._awake:
            self._ui_enter_standby()
        else:
            self._ui_leave_standby()
            self.ui.set_state("LISTENING")

    def _on_manual_wake_request(self, source: str = "manual") -> None:
        """Orb click, mic button or unmute always wakes a sleeping session."""
        self._note_activity()
        if self._wake_mode_active:
            self._wake_up(f"manual:{source}")

    def _on_wake_detect(self):
        """Local offline detection fired — interrupt playback or wake from standby."""
        try:
            if not self._ready or not self.session:
                print("[WakeWord] ⚠️ Ignored — session not ready.")
                return
            if not self._wake_mode_active:
                return
            if (self._barge_in_mode == "wake_word"
                    and self._wake_interrupt_eligible()):
                return self._on_wake_interrupt()
            # Un-mute on the GUI thread so the orb's muted colour follows.
            self.ui._dispatch(self.ui.state_machine.set_muted, False, "wake-word")
            self.ui.muted = False
            self.set_speaking(False)
            self._wake_up("wake-word")
        except Exception as e:
            print(f"[WakeWord] ⚠️ {e}")

    def _watch_wake_idle_once(self) -> None:
        """One inactivity tick; separated out so tests need no real clock."""
        with self._wake_lock:
            if not self._wake_mode_active or not self._awake:
                return
            pending = self._standby_pending
            timeout = self._wake_idle_timeout_s
        if self._session_is_busy():
            self._note_activity()
            return
        quiet_for = time.monotonic() - self._last_activity_ts
        if pending:
            if quiet_for >= WAKE_STANDBY_GRACE_S:
                self._enter_standby(pending, defer=False)
            return
        if quiet_for >= timeout:
            self._enter_standby("idle-timeout", defer=False)

    async def _watch_wake_idle(self):
        """Auto-sleep watchdog: only runs while hands-free mode is awake."""
        while True:
            await asyncio.sleep(WAKE_IDLE_TICK_S)
            try:
                self._watch_wake_idle_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"[WakeWord] Idle watchdog error: {exc}")

    def attach_tray(self):
        """Register optional global shortcuts; the Qt UI owns the tray icon."""
        try:
            from actions import system_tray
            def toggle_wake():
                try:
                    from actions.wake_word import _pick_engine, wake_word as wake_action
                    _, engine = _pick_engine()
                    if not engine.available:
                        self.ui.write_log('SYS: Wake word engine unavailable.')
                        return
                    action = 'stop' if engine._running else 'start'
                    result = wake_action({'action': action})
                    self.ui.write_log(f'SYS: {result}')
                except Exception as exc:
                    self.ui.write_log(f'ERR: Wake word: {exc}')
            callbacks = {
                'toggle_mute': self.ui._toggle_mute,
                'toggle_wake': toggle_wake,
                'hide_show': lambda: self.ui.hide() if self.ui.visible else self.ui.show(),
                'briefing': lambda: self.ui.submit_text("Give me today's daily briefing."),
                'quit': self.ui.quit,
            }
            system_tray.register_hotkeys(callbacks)
        except Exception as exc:
            self.ui.write_log(f'SYS: Global shortcuts unavailable: {exc}')

    def _mark_human_confirmed(self):
        with self._confirmation_lock:
            if not self._pending_card_token:
                return
            self._human_confirmed = True
            self._approved_card_token = self._pending_card_token
        print("[FRIDAY] 🛡️ Human confirmation verified out-of-band.")

    def _request_card_confirmation(self, description, token):
        with self._confirmation_lock:
            self._pending_card_token = token
            self._approved_card_token = None
            self._human_confirmed = False
        request = getattr(self.ui, 'request_confirmation', None)
        if callable(request):
            try:
                request(description, lambda accepted: self._answer_card_confirmation(token, accepted))
            except Exception as exc:
                self.ui.write_log(f'ERR: Could not show confirmation: {exc}')

    def _answer_card_confirmation(self, token, accepted):
        with self._confirmation_lock:
            if token != self._pending_card_token:
                return 'This confirmation is no longer current.'
            self._pending_card_token = None
            if accepted and (not self._loop or not self.session or not self._send_lock):
                self._human_confirmed = False
                self._approved_card_token = None
                return 'Cannot approve while the assistant is disconnected.'
            self._human_confirmed = bool(accepted)
            self._approved_card_token = token if accepted else None
        self._send_text('Yes, I approve the requested action.' if accepted else 'No, I decline the requested action.')
        return 'Approval recorded.' if accepted else 'Request denied.'

    def _has_human_confirmation(self, token):
        with self._confirmation_lock:
            return bool(self._human_confirmed and token and token == self._approved_card_token)

    def _consume_human_confirmation(self, confirmed, token):
        with self._confirmation_lock:
            allowed = not confirmed or (self._human_confirmed and
                token == self._approved_card_token and bool(token))
            if allowed:
                self._human_confirmed = False
                self._pending_card_token = None
                self._approved_card_token = None
            return allowed

    def flush_audio(self):
        """Drop queued TTS when the user switches to text-only mode."""
        queue_ref = self.audio_in_queue
        if queue_ref is None:
            return
        dropped = 0
        try:
            while True:
                queue_ref.get_nowait()
                dropped += 1
        except asyncio.QueueEmpty:
            pass
        except Exception:
            pass
        if hasattr(self, "_wake_ring"):
            self._wake_ring.clear()
        if dropped:
            print(f"[FRIDAY] 🔇 Text-only mode: dropped {dropped} queued audio chunk(s)")

    def _on_silent_change(self, silent: bool):
        if silent:
            self.flush_audio()

    @staticmethod
    def _is_explicit_approval(text):
        # Never interpret a sentence containing an incidental affirmative as consent.
        normalized = " ".join(re.findall(r"\w+", (text or "").lower()))
        return normalized in {"yes", "yeah", "yep", "sure", "ok", "okay", "proceed",
                              "allow", "approve", "i approve", "yes i approve",
                              "ha", "albatta", "evet", "olur"}

    def _on_text_command(self, text: str):
        self._note_activity()
        if self._wake_mode_active:
            self._wake_up("text")
        if not self._loop or not self.session or not self._send_lock:
            return
        if self._is_explicit_approval(text):
            self._mark_human_confirmed()
        self._send_text(text)

    def _send_text(self, text):
        if not self._loop or not self.session or not self._send_lock:
            return
        async def _send():
            async with self._send_lock:
                await self.session.send_realtime_input(text=text)
        asyncio.run_coroutine_threadsafe(_send(), self._loop)

    def set_speaking(self, value: bool):
        with self._speaking_lock:
            if value:
                self._interrupted_render_tail = False
            was = self._is_speaking
            self._is_speaking = value
        if value:
            if not was:
                # Fresh response: reset fallback echo state and onset gates
                # before the barge-in gate evaluates the next mic frame.
                with self._barge_lock:
                    self._echo_ref = 0.0
                    self._speech_started_at = time.monotonic()
                self._echo_guard.reset_turn_gates()
                if self._barge_in_mode == "wake_word":
                    # Close the server-side mic path while FRIDAY plays so
                    # cached pre-playback room audio cannot trigger server VAD,
                    # and tighten the local wake detector's confidence gate.
                    self._arm_wake_turn_gate("speaking")
                    self._set_wake_context(speaking=True)
                    with self._barge_gate_lock:
                        self._post_tts_guard_until = 0.0
            self._set_phase(PHASE_SPEAKING)
        elif was:
            self._echo_guard.reset_turn_gates()
            self._set_wake_context(speaking=False)
            self._disarm_wake_turn_gate()
            if self._barge_in_mode == "wake_word" and not getattr(
                    self, "_local_wake_interrupted", False):
                # Natural end of playback: hold the Live mic closed briefly so
                # speaker tail / background chatter cannot open a stray turn,
                # while the wake detector remains armed on AEC-cleaned audio.
                with self._barge_gate_lock:
                    self._post_tts_guard_until = time.monotonic() + POST_TTS_ECHO_GUARD_S
            with self._barge_gate_lock:
                self._local_wake_interrupted = False
            self.ui._dispatch(self.ui.bridge.setAmplitude, 0.0)
            # The idle window starts only once playback has drained, so the
            # user always gets the full timeout to reply to a finished answer.
            self._note_activity()
            # Releasing must be unconditional. `_set_phase(PHASE_LISTENING)`
            # deliberately does nothing when muted, which left the machine
            # (and audio ducking) stuck on SPEAKING for the rest of the
            # session. release_speech() always publishes the transition.
            self._set_phase(PHASE_LISTENING)
            if self._wake_mode_active and not self._awake:
                self._ui_enter_standby()
            else:
                try:
                    self.ui.stop_speaking()
                except Exception:
                    self._set_phase(PHASE_LISTENING)

    def _persona_info(self) -> tuple[str, str, str]:
        """Return (mode, mood, voice) for the UI header badges."""
        try:
            memory       = load_memory()
            mode, mood   = _get_style_from_memory(memory)
            voice        = _get_voice_from_memory(memory)
            return (mode, mood, voice)
        except Exception:
            return ("normal", "calm", "Aoede")

    def _set_phase(self, phase: str):
        with self._phase_lock:
            self._phase = phase
        # A sleeping session must look dormant even when a late tool result or
        # speech-release callback asks for LISTENING/THINKING.
        if self._wake_mode_active and not self._awake:
            self._ui_enter_standby()
            return
        if phase == PHASE_THINKING:
            self.ui.set_state("THINKING")
        elif phase == PHASE_SPEAKING:
            self.ui.set_state("SPEAKING")
        elif phase == PHASE_WAKE_INTERRUPTING:
            if not self.ui.muted:
                self.ui.set_state("WAKE_INTERRUPTING")
        elif phase == PHASE_LISTENING:
            if not self.ui.muted:
                self.ui.set_state("LISTENING")
        else:
            self.ui.set_state("ONLINE")
    def broadcast_remote(self, payload: dict):
        """Legacy remote event broadcaster (no-op)."""
        pass

    def _safely_send(self, client, payload: dict):
        """Legacy single-client sender (no-op)."""
        pass

    def _current_phase(self) -> str:
        with self._phase_lock:
            return self._phase

    def _schedule_session_reload(self):
        """Mode/voice changed — close the live session shortly so run() reconnects
        and re-applies the system prompt / speech config from memory."""
        if not self._loop or not self.session:
            return

        async def _reload_soon():
            await asyncio.sleep(2.5)
            try:
                await self.session.close()
            except Exception:
                pass

        try:
            asyncio.run_coroutine_threadsafe(_reload_soon(), self._loop)
        except Exception:
            pass

    def _update_rolling(self, user_text: str, friday_text: str):
        if not user_text and not friday_text:
            return
        part = f"User: {user_text}\nFriday: {friday_text}\n"
        self._rolling_parts.append(part)
        self._rolling_len += len(part)
        with self._phase_lock:
            self._roll_turns += 1
        while self._rolling_len > MAX_ROLLING_CHARS and self._rolling_parts:
            old = self._rolling_parts.pop(0)
            self._rolling_len -= len(old)

    def _rolling_digest(self, limit: int = 1400) -> str:
        """Flatten the recent-context buffer into the prompt-able string."""
        joined = "".join(self._rolling_parts)[-MAX_ROLLING_CHARS:]
        if len(joined) > limit:
            joined = joined[-limit:]
            cut = joined.find("\n")
            if cut > 0:
                joined = joined[cut:]
        return joined.strip()

    def _persist_rolling_summary(self):
        """Save a compact summary of recent turns into long-term memory so a
        restart doesn't wipe the conversation context entirely."""
        try:
            with self._phase_lock:
                self._roll_turns = 0
            recent = self._rolling_digest(limit=2000)
            if not recent:
                return
            from datetime import datetime
            stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
            update_memory({
                "notes": {
                    f"conversation_{stamp.replace(' ', '_').replace(':', '-')}": {
                        "value": recent[:400]
                    }
                }
            })
            print("[Memory] 🧠 Rolling summary persisted")
        except Exception as e:
            print(f"[Memory] ⚠️ Could not persist summary: {e}")

    def speak(self, text: str):
        if not self._loop or not self.session or not self._send_lock:
            return
        async def _send():
            async with self._send_lock:
                await self.session.send_realtime_input(text=text)
        asyncio.run_coroutine_threadsafe(_send(), self._loop)

    def _log_tool_error(self, tool_name: str, tr: ToolResult):
        short = str(tr.content)[:120]
        self.ui.write_log(f"ERR: {tool_name} — {short}")
        if tr.error_kind == "fatal":
            self.speak(f"Sir, {tool_name} encountered an error. {short}")

    def _build_tool_handlers(self):
        """name -> (handler(args)->str, timeout_seconds)."""
        ui    = self.ui
        speak = self.speak

        def _agent_task(args):
            from agent.task_queue import get_queue, TaskPriority
            priority_map = {"low": TaskPriority.LOW, "normal": TaskPriority.NORMAL, "high": TaskPriority.HIGH}
            priority = priority_map.get(str(args.get("priority", "normal")).lower(), TaskPriority.NORMAL)
            task_id  = get_queue().submit(goal=args.get("goal", ""), priority=priority, speak=speak)
            return f"Task started (ID: {task_id})."

        def _recall(args):
            from memory.memory_manager import search_memory
            return search_memory(args.get("query", ""), args.get("category", ""))

        def _forget(args):
            from memory.memory_manager import forget_memory
            return forget_memory(args.get("key", ""), args.get("category", "notes"))

        def _clear_mem(args):
            from memory.memory_manager import clear_memory
            return clear_memory(args.get("category", ""))

        def _wake(args):
            from actions import wake_word as wake_module
            action = str(args.get("action") or "status").strip().lower()
            action = wake_module._ACTION_ALIASES.get(action, action)
            # "go to sleep" / "standby" must work even if hands-free mode was
            # not yet enabled: start the trained listener first, then park.
            if action in ("sleep", "standby") and not self._wake_mode_active:
                try:
                    wake_module.wake_word(parameters={"action": "start"}, player=ui)
                except Exception:
                    pass
            result = wake_module.wake_word(parameters=args, player=ui)
            if action in ("sleep", "standby"):
                self._request_standby("voice:" + action)
            elif action in ("set_idle_timeout", "idle_timeout"):
                self._wake_idle_timeout_s = wake_module.get_idle_timeout()
                self._note_activity()
            elif action in ("set_barge_in_mode", "barge_in_mode"):
                self._barge_in_mode = wake_module.get_barge_in_mode()
                self._note_activity()
            return result

        def _save_memory(args):
            category = args.get("category", "notes")
            key      = args.get("key", "")
            value    = args.get("value", "")
            if key and value:
                update_memory({category: {key: {"value": value}}})
                print(f"[Memory] 💾 save_memory: {category}/{key} = {value}")
            return "ok"

        def _set_mode(args):
            mode = _normalize_mode(args.get("mode", ""))
            if not mode:
                return ("Invalid mode. Use: normal, girlfriend, crazy_friend, "
                        "butler, friend, casual.")
            update_memory({"preferences": {"assistant_mode": {"value": mode}}})
            self._schedule_session_reload()
            self.ui.set_persona(*self._persona_info())
            return f"Mode set to: {mode}."

        def _set_voice(args):
            voice = _normalize_voice(args.get("voice", ""))
            if not voice:
                return ("Invalid voice. Use: " + ", ".join(VOICE_NAMES) + ".")
            update_memory({"preferences": {"assistant_voice": {"value": voice}}})
            self._schedule_session_reload()
            self.ui.set_persona(*self._persona_info())
            return f"Voice set to: {voice}."

        def _set_mood(args):
            mood = str(args.get("mood", "")).strip().lower()
            valid = {"calm", "playful", "romantic", "strict"}
            if mood not in valid:
                return f"Invalid mood '{mood}'. Use: calm, playful, romantic, strict."
            update_memory({"preferences": {"assistant_mood": {"value": mood}}})
            self.ui.set_persona(*self._persona_info())
            return f"Mood set to: {mood}."

        def _api_add_key(args):
            import api_keys
            key = str(args.get("key", "")).strip()
            try:
                n = api_keys.add_key(key)
            except ValueError as e:
                return f"❌ {e}"
            return (f"✅ Yangi API kalit qo'shildi (jami: {n}). "
                    "Limit tugagan kalitlar avtomatik aylanadi.")

        def _google_auth(args):
            import google_oauth
            if not google_oauth.is_configured():
                return ("Google OAuth not configured. Add the Desktop OAuth client JSON "
                        "to config/google_oauth.json, or set google_client_id in config/api_keys.json.")
            if google_oauth.has_token():
                return ("Google allaqachon ulangan"
                        + (f" ({google_oauth.email_address()})" if google_oauth.email_address() else "")
                        + ". /google_auth_status bilan ko'ring.")
            info = google_oauth.auth_pkce_start(open_browser=True)
            if not info.get("ok"):
                return f"❌ {info.get('error')}"
            return ("A Google sign-in page has opened in your browser. "
                    "Complete consent there; FRIDAY will finish connecting automatically.\n"
                    f"Fallback link: {info.get('auth_url', '')}")

        def _google_auth_status(args):
            import google_oauth
            return google_oauth.status()

        def _office_pptx(args):
            from actions.office_builder import create_presentation as _make_pptx
            return _make_pptx(
                title=args.get("title", ""),
                slides=args.get("slides") or [],
                filename=args.get("filename"),
                subtitle=args.get("subtitle", ""),
            )

        def _office_xlsx(args):
            from actions.office_builder import create_spreadsheet as _make_xlsx
            return _make_xlsx(
                filename=args.get("filename", "spreadsheet"),
                headers=args.get("headers") or [],
                rows=args.get("rows") or [],
                sheet_name=args.get("sheet_name", "Sheet1"),
                sheets=args.get("sheets"),
                summary=args.get("summary"),
                summary_row=args.get("summary_row"),
            )

        def _smart_home(args):
            from actions.smart_home import smart_home_control as _sh_control
            return _sh_control(
                action=args.get("action", "status"),
                device=args.get("device"),
                value=args.get("value"),
                **{k: args[k] for k in ("room", "color", "temperature", "hvac_mode",
                                        "domain", "query") if k in args},
            )

        def _lazy(mod, fn, *extra_args, **extra_kwargs):
            def invoke(args):
                import importlib
                f = getattr(importlib.import_module(mod), fn)
                return f(parameters=args, *extra_args, **extra_kwargs)
            return invoke

        return {
            "open_app":          (_lazy("actions.open_app", "open_app", response=None, player=ui), 60),
            "weather_report":    (_lazy("actions.weather_report", "weather_action", player=ui), 60),
            "browser_control":   (_lazy("actions.browser_control", "browser_control", player=ui), 120),
            "file_controller":   (_lazy("actions.file_controller", "file_controller", player=ui), 60),
            "send_message":      (_lazy("actions.send_message", "send_message", response=None, player=ui, session_memory=None), 60),
            "reminder":          (_lazy("actions.reminder", "reminder", response=None, player=ui), 30),
            "youtube_video":     (_lazy("actions.youtube_video", "youtube_video", response=None, player=ui), 90),
            "screen_process":    (_lazy("actions.screen_processor", "screen_process", player=ui), 120),
            "computer_settings": (_lazy("actions.computer_settings", "computer_settings", response=None, player=ui), 120),
            "cmd_control":       (_lazy("actions.cmd_control", "cmd_control", player=ui), 120),
            "desktop_control":   (_lazy("actions.desktop", "desktop_control", player=ui), 60),
            "code_helper":       (_lazy("actions.code_helper", "code_helper", player=ui, speak=speak), 180),
            "dev_agent":         (_lazy("actions.dev_agent", "dev_agent", player=ui, speak=speak), 180),
            "agent_task":        (_agent_task, 15),
            "web_search":        (_lazy("actions.web_search", "web_search", player=ui), 90),
            "computer_control":  (_lazy("actions.computer_control", "computer_control", player=ui), 120),
            "system_status":     (_lazy("actions.system_status", "system_status", player=ui), 45),
            "task_manager":      (_lazy("actions.task_manager", "task_manager", player=ui), 60),
            "clipboard":         (_lazy("actions.clipboard", "clipboard_action", player=ui), 45),
            "vision_gesture":    (_lazy("actions.vision_gesture", "vision_gesture", player=ui, speak=speak), 120),
            "recall_memory":     (_recall, 20),
            "forget_memory":     (_forget, 10),
            "clear_memory":      (_clear_mem, 10),
            "game_updater":      (_lazy("actions.game_updater", "game_updater", player=ui, speak=speak), 120),
            "flight_finder":     (_lazy("actions.flight_finder", "flight_finder", player=ui), 120),
            "notify":            (_lazy("actions.notifications", "notify", player=ui), 30),
            "daily_briefing":    (_lazy("actions.daily_briefing", "daily_briefing", player=ui), 120),
            # Guided setup records, trains and activates in one call; it runs as a
            # background task from _receive_audio so the socket keepalive stays alive.
            "wake_word":         (_wake, 1500),
            "save_memory":       (_save_memory, 10),
            "set_mode":          (_set_mode, 10),
            "set_voice":         (_set_voice, 10),
            "set_mood":          (_set_mood, 10),
            "gmail":             (_lazy("actions.gmail", "gmail_action", response=None, player=ui), 60),
            "read_pdf":          (_lazy("actions.pdf_reader", "read_pdf", response=None, player=ui), 60),
            "pdf_qa":            (_lazy("actions.pdf_reader", "pdf_qa", response=None, player=ui), 90),
            "autostart":         (_lazy("actions.autostart", "autostart_action", response=None, player=ui), 20),
            "vision_click":      (_lazy("actions.vision_click", "vision_click_action", response=None, player=ui), 90),
            "monitor_alerts":    (_lazy("actions.monitor", "monitor_action", response=None, player=ui), 15),
            "pc_health":         (_lazy("actions.guardian", "guardian_action", response=None, player=ui), 15),
            "email_watch":       (_lazy("actions.monitor", "email_watch_action", response=None, player=ui), 15),
            "translate":         (_lazy("actions.translate", "translate_action", response=None, player=ui), 45),
            "media_control":     (_lazy("actions.media_control", "media_control_action", response=None, player=ui), 20),
            "read_document":     (_lazy("actions.document_qa", "read_document", response=None, player=ui), 45),
            "document_qa":       (_lazy("actions.document_qa", "document_qa", response=None, player=ui), 90),
            "api_add_key":       (_api_add_key, 15),
            "google_auth":       (_google_auth, 30),
            "google_auth_status": (_google_auth_status, 15),
            "calendar":          (_lazy("actions.calendar", "calendar_action", response=None, player=ui), 60),
            "drive":             (_lazy("actions.drive", "drive_action", response=None, player=ui), 60),
            "schedule":          (lambda a: self._schedule(a), 30),
            "create_presentation": (_office_pptx, 60),
            "create_spreadsheet":  (_office_xlsx, 60),
            "smart_home_control":  (_smart_home, 30),
        }

    async def _run_safety_gate(self, name: str, args: dict) -> ToolResult | None:
        """Shared loop-guard, confirmation-token, human-consent, and face-verify gate.
        Returns a ToolResult if the call is blocked, or None if it may proceed."""
        from safety import (
            needs_confirmation, describe, CONFIRM_MESSAGE, classify, Risk,
            CONFIRM_PARAM, CONFIRM_TOKEN_PARAM, issue_confirmation_token, sanitize,
        )
        confirm = bool(args.pop(CONFIRM_PARAM, False))
        confirm_token = str(args.pop(CONFIRM_TOKEN_PARAM, ""))
        face_verify = bool(args.pop("face_verify", False))

        high_risk = classify(name, args) == Risk.HIGH
        if confirm and high_risk and not confirm_token and not self._has_human_confirmation(confirm_token):
            # First-call confirm=True with no token and no prior human approval:
            # treat as an unconfirmed first request so the pending token & UI card are created.
            confirm = False
        if confirm and high_risk and not self._has_human_confirmation(confirm_token):
            reason = "no matching human approval (or missing confirmation token)"
            print(f"[FRIDAY] ⛔ {name} confirmation rejected: {reason}")
            self.ui.write_log(f"SECURITY: {name} confirmation rejected: {reason}")
            log_tool(name, sanitize(name, args), error=reason)
            return ToolResult(
                ok=True,
                content="Action blocked: human user has not verbally approved this yet.",
                error_kind="confirmation",
            )
        if needs_confirmation(name, args, confirm=confirm, confirm_token=confirm_token):
            token = issue_confirmation_token(name, args) if not confirm else ""
            if confirm:
                reason = "token invalid, expired, or arguments differ"
                print(f"[FRIDAY] ⛔ {name} confirmation rejected: {reason}")
                self.ui.write_log(f"SECURITY: {name} confirmation rejected: {reason}")
            else:
                self.ui.write_log(f"SECURITY: '{describe(name, args)}' requires your approval.")
                print(f"[FRIDAY] ⛔ {name} blocked — confirmation required")
            if token:
                self._request_card_confirmation(
                    f"{describe(name, args)}\n\n{json.dumps(sanitize(name, args), ensure_ascii=False, indent=2, default=str)}",
                    token,
                )
            log_tool(name, sanitize(name, args), error="confirmation required")
            return ToolResult(
                ok=True,
                content=("Confirmation rejected: token invalid, expired, or arguments differ. "
                         "Request a new confirmation for the exact action." if confirm else
                         CONFIRM_MESSAGE.format(desc=describe(name, args), param=CONFIRM_PARAM)
                         + f"\n[token: {token}]"),
                error_kind="confirmation",
            )
        if high_risk and confirm and not self._consume_human_confirmation(confirm, confirm_token):
            print(f"[FRIDAY] ⛔ {name} confirmation rejected: human approval changed before redemption")
            self.ui.write_log(f"SECURITY: '{name}' blocked — no verbal consent.")
            return ToolResult(
                ok=True,
                content="Action blocked: human user has not verbally approved this yet. Ask the user for permission first.",
                error_kind="confirmation",
            )
        if high_risk and confirm:
            self.ui.write_log(f"SECURITY: '{name}' approved by user.")
        if face_verify:
            from actions.vision_gesture import vision_gesture

            identity = await run_sync_tool(
                lambda: vision_gesture({"action": "verify_identity"}, player=self.ui),
                "face_identity_verification",
                timeout=30,
            )
            if not identity.ok or not str(identity.content).lower().startswith("identity verified:"):
                return ToolResult(
                    ok=False,
                    content="Face identity verification failed. The requested action was not executed.",
                    error_kind="identity",
                )
        # Only calls that have passed the gate count as executions. A freshly
        # approved action starts a new sequence even after earlier executions.
        if high_risk and confirm:
            self.loop_guard.reset()
        blocked = self.loop_guard.check(name, args)
        if blocked:
            print(f"[FRIDAY] 🛑 {name} blocked by loop guard")
            return ToolResult(ok=False, content=blocked, error_kind="loop")
        return None

    async def _dispatch_tool(self, name: str, args: dict) -> ToolResult:
        self._note_activity()
        from safety import sanitize as _sanitize
        gate_result = await self._run_safety_gate(name, args)
        if gate_result is not None:
            return gate_result

        entry = self._tool_handlers.get(name)
        if entry is None:
            return ToolResult(ok=False, content=f"Unknown tool: {name}", error_kind="fatal")

        print(f"[FRIDAY] 🔧 {name} {_sanitize(name, args)}")
        fn, timeout = entry
        return await run_sync_tool(lambda: fn(args), name, timeout=timeout)

    def _build_config(self) -> types.LiveConnectConfig:
        from datetime import datetime

        memory     = load_memory()
        mem_str    = format_memory_for_prompt(memory)
        mode, mood = _get_style_from_memory(memory)
        voice      = _get_voice_from_memory(memory)
        sys_prompt = _load_system_prompt()

        now      = datetime.now()
        time_str = now.strftime("%A, %B %d, %Y — %I:%M %p")
        time_ctx = (
            f"[CURRENT DATE & TIME]\n"
            f"Right now it is: {time_str}\n"
            f"Use this to calculate exact times for reminders.\n\n"
        )

        style_ctx = (
            "[ASSISTANT MODE & MOOD]\n"
            f"Mode: {mode}\n"
            f"Mood: {mood}\n"
            f"Voice: {voice}\n"
            "Follow the mode/mood rules from the system prompt.\n\n"
        )

        parts = [time_ctx]
        recent_ctx = self._rolling_digest(limit=1400)
        if recent_ctx:
            parts.append(
                "[RECENT CONVERSATION — use it to stay consistent, but focus on what the user just said]\n"
                + recent_ctx + "\n"
            )
        if mem_str:
            parts.append(mem_str)
        parts.append(style_ctx)
        parts.append(sys_prompt)

        return types.LiveConnectConfig(
            response_modalities=["AUDIO"],
            output_audio_transcription={},
            input_audio_transcription={},
            realtime_input_config=_build_realtime_input_config(types),
            system_instruction="\n".join(parts),
            tools=[{"function_declarations": TOOL_DECLARATIONS}],
            # FRIDAY does not retain/bind server resumption handles to a
            # project/key or outstanding tool calls. A reconnect is therefore
            # a fresh session; this avoids cross-project resume and tool replay.
            session_resumption=None,
            context_window_compression=types.ContextWindowCompressionConfig(
                sliding_window=types.SlidingWindow()
            ),
            thinking_config=types.ThinkingConfig(
                thinking_level=THINKING_LEVEL
            ),
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(
                        voice_name=voice
                    )
                )
            ),
        )

    async def _execute_tool(self, fc) -> types.FunctionResponse:
        name = fc.name
        args = dict(fc.args or {})
        self._note_activity()

        from safety import sanitize as _sanitize
        log_tool(name, _sanitize(name, args))
        print(f"[FRIDAY] 🔧 {name}  {_sanitize(name, args)}")
        self.ui.set_state("THINKING")

        # ── save_memory: sessiz, hızlı, Gemini'ye bildirim yok ───────────────
        if name == "save_memory":
            category = args.get("category", "notes")
            key      = args.get("key", "")
            value    = args.get("value", "")
            if key and value:
                update_memory({category: {key: {"value": value}}})
                print(f"[Memory] 💾 save_memory: {category}/{key} = {value}")
            if not self.ui.muted:
                self.ui.set_state("LISTENING")
            return types.FunctionResponse(
                id=fc.id, name=name,
                response={"result": "ok", "silent": True}
            )

        # ── set_mode / set_mood / set_voice: persist style across sessions ──
        if name == "set_mode":
            mode = _normalize_mode(args.get("mode", ""))
            if not mode:
                return types.FunctionResponse(
                    id=fc.id, name=name,
                    response={"result": ("Invalid mode. Use: normal, girlfriend, "
                                         "crazy_friend, butler, friend, casual.")}
                )
            update_memory({"preferences": {"assistant_mode": {"value": mode}}})
            self._schedule_session_reload()
            if not self.ui.muted:
                self.ui.set_state("LISTENING")
            return types.FunctionResponse(
                id=fc.id, name=name,
                response={"result": f"Mode set to: {mode}."}
            )

        if name == "set_voice":
            voice = _normalize_voice(args.get("voice", ""))
            if not voice:
                return types.FunctionResponse(
                    id=fc.id, name=name,
                    response={"result": ("Invalid voice. Use: "
                                          + ", ".join(VOICE_NAMES) + ".")}
                )
            update_memory({"preferences": {"assistant_voice": {"value": voice}}})
            self._schedule_session_reload()
            if not self.ui.muted:
                self.ui.set_state("LISTENING")
            return types.FunctionResponse(
                id=fc.id, name=name,
                response={"result": f"Voice set to: {voice}."}
            )

        if name == "set_mood":
            mood = str(args.get("mood", "")).strip().lower()
            valid = {"calm", "playful", "romantic", "strict"}
            if mood not in valid:
                return types.FunctionResponse(
                    id=fc.id, name=name,
                    response={"result": f"Invalid mood '{mood}'. Use: calm, playful, romantic, strict."}
                )
            update_memory({"preferences": {"assistant_mood": {"value": mood}}})
            if not self.ui.muted:
                self.ui.set_state("LISTENING")
            return types.FunctionResponse(
                id=fc.id, name=name,
                response={"result": f"Mood set to: {mood}."}
            )

        result = "Done."

        # ── Loop guard: stop identical-arg / ping-pong tool loops in live mode ──
        gate_result = await self._run_safety_gate(name, args)
        if gate_result is not None:
            if not self.ui.muted:
                self.ui.set_state("LISTENING")
            return types.FunctionResponse(
                id=fc.id, name=name,
                response={"result": gate_result.content}
            )
        try:
            # Uniform dispatch through the shared handler table so every
            # declared tool gets a timeout.
            entry = self._tool_handlers.get(name)
            if entry is not None:
                handler, timeout = entry
                from agent.resilience import run_sync_tool
                r = await run_sync_tool(lambda: handler(args), name, timeout=timeout)
                result = r.content or f"{name} done."
            else:
                result = f"Unknown tool: {name}"

        except Exception as e:
            result = f"Tool '{name}' failed: {e}"
            traceback.print_exc()
            log_tool(name, args, error=e)
            self.ui.write_log(f"ERR: {name} — {str(e)[:120]}")
            try:
                self.speak(f"Sir, {name} hit an error. {str(e)[:80]}")
            except Exception:
                pass


        if not self.ui.muted:
            self.ui.set_state("LISTENING")

        log_tool(name, args, result=result)
        print(f"[FRIDAY] 📤 {name} → {str(result)[:80]}")

        # ── Result: tek cümle söyle, dur ──────────────────────────────────────
        return types.FunctionResponse(
            id=fc.id, name=name,
            response={"result": result}
        )

    def _schedule(self, args: dict) -> str:
        """In-app timed actions: when they fire, Friday speaks reminders
        instead of relying on Windows Task Scheduler."""
        action = str(args.get("action", "list")).lower().strip()
        now = time.time()

        with self._sched_lock:
            if action in ("set", "add", "create"):
                try:
                    seconds = max(10, int(args.get("seconds", 60)))
                except (TypeError, ValueError):
                    return "I need `seconds` as a number."
                message = str(args.get("message", "Reminder")).strip() or "Reminder"
                sid = max((s.get("id", 0) for s in self._schedules), default=0) + 1
                self._schedules.append({
                    "id": sid, "fire_at": now + seconds,
                    "message": message, "fired": False,
                })
                when = self._fmt_time(now + seconds)
                return (f"Scheduled: '{message}' in {seconds}s (ID {sid}, fires at {when}). "
                        "I will speak up and display a notification.")

            if action in ("cancel", "delete", "remove"):
                try:
                    sid = int(args.get("id", 0))
                except (TypeError, ValueError):
                    return "I need `id` as a number."
                for s in self._schedules:
                    if s.get("id") == sid:
                        self._schedules.remove(s)
                        return f"Cancelled schedule ID {sid}."
                return f"No scheduled action with ID {sid}, sir."

            # list / status
            pending = [s for s in self._schedules if not s.get("fired")]
            if not pending:
                return "No active scheduled actions, sir."
            lines = [f"ID {s['id']} → '{s['message']}' at {self._fmt_time(s['fire_at'])}"
                     for s in pending[:8]]
            return "Active schedules: " + "; ".join(lines)

    @staticmethod
    def _fmt_time(ts: float) -> str:
        try:
            return time.strftime("%I:%M %p", time.localtime(ts))
        except Exception:
            return "?"

    async def _scheduler_loop(self):
        """Fire due scheduled actions — speak + notify, once each."""
        try:
            from actions.notifications import notify
        except Exception:
            notify = None
        while True:
            try:
                due = []
                with self._sched_lock:
                    for s in self._schedules:
                        if not s.get("fired") and time.time() >= s.get("fire_at", 0):
                            due.append(s)
                            s["fired"] = True
                for s in due:
                    msg = f"⏰ Reminder: {s['message']}"
                    print(f"[Scheduler] 🔔 {msg}")
                    if self.session:
                        self.speak(msg)
                    self.ui.write_log(msg)
                    if notify:
                        try:
                            await asyncio.to_thread(
                                notify,
                                {"title": "Friday", "message": s["message"]},
                                self.ui)
                        except Exception:
                            pass
            except Exception as e:
                print(f"[Scheduler] ⚠️ {e}")
            await asyncio.sleep(5)

    async def _monitor_loop(self, interval: float = 30.0):
        """Background watchdog: speak + push any newly-triggered alert."""
        from actions.monitor import check_rules as check_monitor_rules, check_email_watch
        from actions.guardian import check_guardian
        from actions.notifications import notify as _notify_action
        while True:
            try:
                alerts = await asyncio.to_thread(check_monitor_rules)
                for text in alerts:
                    print(f"[Monitor] 🔔 {text}")
                    self.ui.write_log(text)
                    if self.session:
                        self.speak(text)
            except Exception as e:
                print(f"[Monitor] ⚠️ {e}")
            try:
                alerts = await asyncio.to_thread(check_guardian)
                for text in alerts:
                    print(f"[Guardian] 🔔 {text}")
                    self.ui.write_log(text)
                    await asyncio.to_thread(
                        _notify_action,
                        {"title": "PC Health", "message": text},
                        self.ui)
                    if self.session:
                        self.speak(text)
            except Exception as e:
                print(f"[Guardian] ⚠️ {e}")
            try:
                for text in await asyncio.to_thread(check_email_watch):
                    print(f"[Email] 🔔 {text}")
                    self.ui.write_log(text)
                    await asyncio.to_thread(
                        _notify_action,
                        {"title": "Friday", "message": text},
                        self.ui)
                    if self.session:
                        self.speak(text)
            except Exception as e:
                print(f"[Email] ⚠️ {e}")
            await asyncio.sleep(interval)

    async def _send_realtime(self):
        while True:
            msg = await self.out_queue.get()
            async with self._send_lock:
                if msg.get("control") == "audio_stream_end":
                    # Flush server-side cached mic audio when the client closes
                    # its mic during playback (automatic VAD mode only).
                    await self.session.send_realtime_input(audio_stream_end=True)
                    continue
                await self.session.send_realtime_input(
                    audio=types.Blob(data=msg["data"], mime_type=msg["mime_type"])
                )

    async def _listen_audio(self):
        """One continuous mic capture stream → AEC → router → wake / Live API.

        The stream is opened exactly once per session and is never closed or
        reopened when switching between SPEAKING and LISTENING, avoiding
        Windows WASAPI device contention and the ~200-400 ms PortAudio restart
        that used to clip the first words of a wake-word command.
        """
        print("[FRIDAY] 🎤 Mic started")
        loop = asyncio.get_running_loop()

        def callback(indata, frames, time_info, status):
            with self._speaking_lock:
                assistant_speaking = self._is_speaking
            # While the wake-word recorder/test owns the microphone, the user is
            # repeating "Hey Friday" on purpose: forward nothing to Gemini so the
            # live session cannot reply, talk over the prompts, or fire a
            # duplicate wake_word(record) call.
            recording = _wake_recording_active()
            # Wake-word standby is NOT the same thing as user mute: in standby
            # the local detector keeps listening while the Gemini mic path is
            # completely closed (zero room chatter reaches the session).
            awake_for_mic = not self._wake_mode_active or self._awake
            now = time.monotonic()
            with self._barge_gate_lock:
                command_pending = self._wake_command_pending
                tail_guard = now < self._post_tts_guard_until
                turn_gated = self._wake_turn_gated
            mode = self._barge_in_mode
            phase = self._current_phase()
            # PHASE_WAKE_INTERRUPTING is intentionally NOT a hold: the ring
            # tail and following command must flow to Live immediately.
            wake_hold = (turn_gated or assistant_speaking or tail_guard
                         or phase == PHASE_THINKING)
            privacy_blocked = self.ui.muted or recording

            raw_pcm = indata.tobytes() if indata is not None else b""
            clean_pcm = raw_pcm
            clean_frame = indata
            samples = None
            if not privacy_blocked and np is not None and getattr(indata, "size", 0) > 0:
                try:
                    samples = indata.astype(np.float32).reshape(-1) / 32768.0
                    cleaned = self._echo_guard.cancel_echo(samples, indata)
                    if isinstance(cleaned, np.ndarray):
                        clean_frame = cleaned
                        clean_pcm = cleaned.astype(np.int16).tobytes()
                except Exception:
                    samples = None

            if privacy_blocked:
                with self._barge_gate_lock:
                    self._wake_command_pending = False
                    self._post_tts_guard_until = 0.0
                self._barge_preroll.clear()
                self._last_barge_flush_preroll = False
                self._interrupted_render_tail = False
                self._echo_guard.reset_reference()
                self._wake_ring.clear()
            else:
                # Continuous ring: preserves the audio right after "Hey Friday"
                # so the Live API sees an unbroken stream with no clipped words.
                self._wake_ring.push(clean_pcm)
                # Keep the local wake detector active whenever the Live mic is
                # closed: idle/standby, THINKING/tool execution, pending model
                # response, AI playback, wake interrupt and the post-TTS guard.
                wake_listening = (
                    (not awake_for_mic)
                    or (mode == "wake_word" and wake_hold)
                )
                if wake_listening and samples is not None:
                    self._feed_wake_detector(clean_frame)

                if mode == "wake_word":
                    gate_open = awake_for_mic and not wake_hold
                elif mode == "open_mic":
                    gate_open = awake_for_mic
                else:
                    gate_open = awake_for_mic and not assistant_speaking

                if gate_open:
                    if command_pending:
                        with self._barge_gate_lock:
                            self._wake_command_pending = False
                        tail = self._wake_ring.tail(WAKE_TAIL_KEEP_S)
                        if tail:
                            # call_soon_threadsafe from this callback thread
                            # preserves FIFO order with the current frame.
                            loop.call_soon_threadsafe(self._safe_put_mic, tail)
                        if self._current_phase() == PHASE_WAKE_INTERRUPTING:
                            self._set_phase(PHASE_LISTENING)
                    if mode == "open_mic" and assistant_speaking:
                        # Legacy headphone mode: echo-gated direct barge-in.
                        forward = self._barge_in_passes(indata)
                        if forward and self._last_barge_flush_preroll:
                            self._last_barge_flush_preroll = False
                            for pr_data in list(self._barge_preroll):
                                loop.call_soon_threadsafe(self._safe_put_mic, pr_data)
                            self._barge_preroll.clear()
                        elif not forward:
                            try:
                                if indata is not None and getattr(indata, "size", 0) > 0:
                                    self._barge_preroll.append(indata.tobytes())
                            except Exception:
                                pass
                    elif (mode == "open_mic" and not assistant_speaking
                          and self._interrupted_render_tail
                          and self._echo_guard.has_active_reference()):
                        samples_in = indata.astype(np.float32).reshape(-1) / 32768.0
                        forward = self._echo_guard.evaluate(samples_in, tail_only=True)[0]
                    else:
                        forward = True
                    if forward:
                        loop.call_soon_threadsafe(self._safe_put_mic,
                                                  clean_pcm if mode == "wake_word" else raw_pcm)
                else:
                    self._barge_preroll.clear()
                    self._last_barge_flush_preroll = False
                    if wake_hold or mode == "disabled":
                        self._interrupted_render_tail = False

            # Voice reactivity: feed live mic energy to the Siri orb so the
            # ribbons respond to the user's voice in real time. Kept cheap and
            # throttled (~30 Hz) so the audio callback never blocks and the
            # cross-thread dispatcher is never flooded. While dormant the orb
            # always gets 0.0, so background noise cannot animate the dock.
            try:
                if (np is not None and not wake_hold
                        and not self.ui.muted and not recording):
                    rms = float(np.sqrt(np.mean(
                        np.square(indata.astype(np.float32))))) / 32768.0
                    amp = min(1.0, rms * 3.0) if awake_for_mic else 0.0
                    if awake_for_mic and rms >= MIC_ACTIVITY_RMS:
                        # Continuous speech must never time out mid-sentence.
                        self._note_activity()
                else:
                    amp = 0.0
            except Exception:
                amp = 0.0
            if not assistant_speaking and now - self._last_mic_amp_ts > 0.03:
                self._last_mic_amp_ts = now
                self.ui._dispatch(self.ui.bridge.setAmplitude, amp)

        try:
            if sd is None:
                print("[FRIDAY] ⚠️ sounddevice not available — mic disabled")
                while True:
                    await asyncio.sleep(3600)

            try:
                with sd.InputStream(
                    samplerate=SEND_SAMPLE_RATE,
                    channels=CHANNELS,
                    dtype="int16",
                    blocksize=CHUNK_SIZE,
                    callback=callback,
                ):
                    print("[FRIDAY] 🎤 Mic stream open")
                    while True:
                        await asyncio.sleep(0.1)
            except Exception as e:
                print(f"[FRIDAY] ⚠️ Microphone unavailable ({e}) — continuing in text mode")
                self.ui.write_log(f"SYS: Mic unavailable ({str(e)[:60]}).")
                while True:
                    await asyncio.sleep(3600)
        finally:
            self._barge_preroll.clear()
            self._last_barge_flush_preroll = False
            self._echo_guard.reset_turn_gates()
            self._wake_ring.clear()

    def _safe_put_mic(self, data):
        queue = self.out_queue
        if queue is None or not data:
            return
        try:
            queue.put_nowait({"data": data, "mime_type": "audio/pcm"})
        except asyncio.QueueFull:
            pass

    def _safe_put_control(self, kind: str):
        """Queue a Live API control message in order with mic PCM frames."""
        queue = self.out_queue
        if queue is None:
            return
        try:
            queue.put_nowait({"control": kind})
        except asyncio.QueueFull:
            pass

    def barge_in_diagnostics(self) -> dict:
        """Return bounded diagnostic counters for echo suppression & barge-in."""
        stats = self._echo_guard.stats()
        stats["playback_epoch"] = self._playback_epoch
        stats["intake_quarantined"] = self._intake_quarantined
        stats["mode"] = self._barge_in_mode
        stats["wake_external_feed"] = self._wake_external_feed
        stats["ring"] = self._wake_ring.stats()
        with self._barge_gate_lock:
            stats["wake_command_pending"] = self._wake_command_pending
            stats["wake_turn_gated"] = self._wake_turn_gated
            stats["wake_gate_reason"] = self._wake_gate_reason
            stats["post_tts_guard"] = time.monotonic() < self._post_tts_guard_until
        stats["unexpected_interruptions"] = self._unexpected_interruptions
        return stats

    def _barge_in_passes(self, indata) -> bool:
        """Echo-aware decision for one mic frame captured during playback.

        Runs on the PortAudio callback thread.

        * When playback PCM is flowing through ``_play_audio``,
          ``self._echo_guard`` aligns each mic frame against the recent 24 kHz
          render reference (across 0..960 ms) and separates near-end user
          speech from linear/reverberant speaker echo with multi-frame
          confirmation + onset pre-roll (0 ms lag for high-SNR barge-in).
        * When no recent playback reference exists (e.g. pre-audio window or
          unit tests invoking the gate directly), falls back to the envelope
          threshold ``max(BARGE_IN_RMS, BARGE_IN_ECHO_FACTOR * _echo_ref)``
          while still allowing high-SNR early speech (>= ``BARGE_IN_IMMEDIATE_RMS``).
        """
        if np is None:
            return False
        try:
            if indata is None or getattr(indata, "size", 0) == 0:
                return False
            arr = indata.astype(np.float32).reshape(-1)
            if arr.size == 0 or not np.all(np.isfinite(arr)):
                return False
            samples = arr / 32768.0
        except Exception:
            return False

        now = time.monotonic()
        if self._echo_guard.has_active_reference(now):
            forward, flush_pr, res_est, r2_best = self._echo_guard.evaluate(samples)
            self._last_barge_flush_preroll = flush_pr
            if forward and (now - self._last_barge_log_ts >= 1.0):
                self._last_barge_log_ts = now
                print(
                    f"[BargeIn] 🎙️ Mic gate opened during playback "
                    f"(res={res_est:.3f}, r2={r2_best:.2f}, preroll={flush_pr})"
                )
            return forward

        self._last_barge_flush_preroll = False
        rms = float(np.sqrt(np.mean(samples * samples)))
        if not np.isfinite(rms):
            return False
        self._echo_guard.reset_turn_gates()
        with self._barge_lock:
            if now - self._speech_started_at < BARGE_IN_ADAPT_S:
                if rms >= BARGE_IN_IMMEDIATE_RMS:
                    return True
                self._echo_ref += BARGE_IN_ECHO_ALPHA * (rms - self._echo_ref)
                return False
            floor = max(BARGE_IN_RMS, BARGE_IN_ECHO_FACTOR * self._echo_ref)
            if rms < floor:
                self._echo_ref += BARGE_IN_ECHO_ALPHA * (rms - self._echo_ref)
                return False
            return True

    def _is_intake_quarantined(self) -> bool:
        """True while audio of the interrupted turn must be dropped.

        The quarantine ends at the cancelled turn's ``turn_complete`` (the
        documented ``interrupted > turn_complete`` sequence) or, if that event
        never arrives, after ``INTERRUPT_STALE_AUDIO_GUARD_S`` so a missing
        provider event cannot mute subsequent responses. The expiry side
        effect also forgets the pending completion, because the event it was
        waiting for is no longer trustworthy.
        """
        if not self._intake_quarantined:
            return False
        if time.monotonic() - self._interruption_at > INTERRUPT_STALE_AUDIO_GUARD_S:
            self._intake_quarantined = False
            self._interrupted_turn_pending = False
            return False
        return True

    def _accept_interruption(self, *, quarantine: bool = True,
                             origin: str = "provider") -> None:
        """Invalidate everything that belongs to an interrupted response.

        The single local interruption lifecycle: called from the receive task
        when the provider reports ``server_content.interrupted`` — the
        documented signal to stop playback and empty the queue. It bumps the
        playback epoch (so a chunk or slice dequeued by ``_play_audio`` is
        aborted immediately), flushes queued audio, releases the speaking flag
        (which re-opens the mic gate) and quarantines late audio of an active
        cancelled turn until its ``turn_complete``. Idempotent and fully
        synchronous: it never touches the Live session, the mic queue or the
        wake state, so repeated interruptions cannot leak resources and the
        next response starts from a clean slate.
        """
        self._interrupted_render_tail = self._echo_guard.has_active_reference()
        self._playback_epoch += 1
        self._active_response_open = False
        self._turn_already_completed = False
        self._clear_stale_playback()
        with self._barge_gate_lock:
            self._local_wake_interrupted = False
        if quarantine:
            self._intake_quarantined = True
            self._interrupted_turn_pending = True
            self._interruption_at = time.monotonic()
        else:
            self._intake_quarantined = False
            self._interrupted_turn_pending = False
        self._turn_complete = False
        dropped = 0
        queue = self.audio_in_queue
        if queue is not None:
            try:
                while True:
                    queue.get_nowait()
                    dropped += 1
            except asyncio.QueueEmpty:
                pass
            except Exception:
                pass
        try:
            self.set_speaking(False)
        except Exception:
            pass
        if origin == "wake":
            print(f"[BargeIn] ⚡ Wake-initiated interruption accepted — "
                  f"dropped {dropped} queued audio chunk(s)")
        else:
            print(f"[FRIDAY] ⏹ Interruption accepted — "
                  f"dropped {dropped} queued audio chunk(s)")

    def _cancel_background_tool_calls(self, ids) -> None:
        """Honour a provider ``tool_call_cancellation`` (interruption discard).

        On interruption the server discards pending function calls and lists
        their IDs. A background task that has not started is cancelled before
        it can execute; one already inside its worker thread is cancelled at
        its next await, so its result is never sent into the discarded turn or
        replayed. IDs are also recorded in the bounded duplicate cache: a
        cancelled call must never be dispatched again if re-delivered. Inline
        calls have already run by the time cancellation is observable (the
        receive loop serialises them) and are intentionally left alone —
        completed side effects are never replayed.
        """
        handled = False
        for call_id in ids or ():
            if not isinstance(call_id, str) or not call_id:
                continue
            if call_id not in self._seen_tool_call_ids:
                self._seen_tool_call_ids[call_id] = self._session_generation
                if len(self._seen_tool_call_ids) > 512:
                    self._seen_tool_call_ids.popitem(last=False)
            task = self._pending_background_tools.pop(call_id, None)
            if task is not None and not task.done():
                task.cancel()
                handled = True
        if handled:
            print("[FRIDAY] ⛔ provider cancelled pending background tool call(s)")

    async def _watch_speaking(self):
        """Backstop for a "speaking" flag that nothing else released.

        This used to fire on every normal reply: it compared against
        ``_last_play_ts`` (the last chunk that *arrived* from the network) with
        a 25s ceiling. Whenever the model went quiet to run a tool call, the
        flag stayed set -- the player never sees a ``turn_complete`` in that
        case -- and roughly one reply later the watchdog "force-cleared" a flag
        that had simply been forgotten. Meanwhile audio ducking stayed engaged.

        It now measures silence from the last chunk actually handed to the
        speaker, and only clears when the queue has been empty for the whole
        grace period, so it cannot cut a reply off mid-sentence.
        """
        while True:
            await asyncio.sleep(SPEAKING_WATCHDOG_TICK_S)
            with self._speaking_lock:
                speaking = self._is_speaking
                last     = self._last_audio_write_ts
            if not speaking or not last:
                continue
            silent_for = time.monotonic() - last
            if (silent_for > SPEAKING_WATCHDOG_S
                    and _speech_should_release(silent_for,
                                               self.audio_in_queue.empty())):
                print(f"[FRIDAY] ⏱ Speaking watchdog fired — "
                      f"{silent_for:.1f}s of silence, force-cleared")
                self.set_speaking(False)

    async def _receive_audio(self):
        print("[FRIDAY] 👂 Recv started")
        # A fresh receive loop belongs to a fresh session: a quarantine left
        # by the previous session must never mute its successor.
        self._intake_quarantined = False
        self._interrupted_turn_pending = False
        self._active_response_open = False
        self._turn_already_completed = False
        out_buf, in_buf = [], []
        input_approval_handled = False

        try:
            while True:
                async for response in self.session.receive():
                    sc = response.server_content

                    # Official Live contract: when the model generation is
                    # interrupted, stop playback and empty the playback queue.
                    # Checked before the data branch so a message carrying
                    # both fields can never retain obsolete audio.
                    if sc is not None and getattr(sc, "interrupted", False):
                        # If the previous provider turn already emitted
                        # `turn_complete` and no new response has started on the
                        # wire, flush local audio/flags without arming intake
                        # quarantine for a phantom second `turn_complete`.
                        idle_after_turn = (
                            self._turn_already_completed
                            and not self._active_response_open
                        )
                        # A locally accepted wake-word interrupt already flushed
                        # playback and opened the mic for the new command; the
                        # provider's `interrupted` must not quarantine that audio.
                        with self._barge_gate_lock:
                            local_wake = self._local_wake_interrupted
                            self._local_wake_interrupted = False
                        if self._barge_in_mode == "wake_word" and not local_wake:
                            # No local "Hey Friday" fired: this came from stray
                            # ambient or external speaker audio reaching server
                            # VAD. Ignore it instead of flushing playback.
                            self._unexpected_server_interruption()
                        else:
                            self._accept_interruption(
                                quarantine=not (idle_after_turn or local_wake),
                                origin="wake" if local_wake else "provider",
                            )

                    if (response.data
                            and not getattr(self.ui, "silent_mode", False)
                            and not self._is_intake_quarantined()
                            and not self._stale_playback_active()):
                        self._turn_complete = False
                        self._turn_already_completed = False
                        self._active_response_open = True
                        self.audio_in_queue.put_nowait(response.data)

                    if sc:

                        if sc.output_transcription and sc.output_transcription.text:
                            self._note_activity()
                            # Transcription ordering relative to `interrupted`
                            # is not guaranteed: never re-raise the speaking
                            # flag for the cancelled turn (that would close
                            # the mic gate the interruption just reopened).
                            if (not getattr(self.ui, "silent_mode", False)
                                    and not self._is_intake_quarantined()
                                    and not self._stale_playback_active()):
                                self._turn_complete = False
                                self._turn_already_completed = False
                                self._active_response_open = True
                                self.set_speaking(True)
                            txt = sc.output_transcription.text.strip()
                            if txt:
                                out_buf.append(txt)
                                self.ui.set_live_transcript(" ".join(out_buf))

                        if sc.input_transcription and sc.input_transcription.text:
                            self._note_activity()
                            txt = sc.input_transcription.text.strip()
                            if txt:
                                in_buf.append(txt)
                                self.ui.set_live_transcript(" ".join(in_buf))

                        if sc.turn_complete:
                            self._note_activity()
                            self._active_response_open = False
                            self._turn_already_completed = True
                            self._clear_stale_playback()
                            if self._barge_in_mode == "wake_word":
                                if not self._is_speaking:
                                    # Response generation is done and no
                                    # playback is draining: keep a short echo
                                    # guard, then reopen the mic for follow-up.
                                    self._disarm_wake_turn_gate()
                                    with self._barge_gate_lock:
                                        self._post_tts_guard_until = (
                                            time.monotonic() + POST_TTS_ECHO_GUARD_S)
                                # If playback is still draining, set_speaking(False)
                                # will disarm the gate when audio completes.
                            if self._interrupted_turn_pending:
                                # This completes the *cancelled* turn: the
                                # playback release flag belongs to the real
                                # end of speech only, and the queue was
                                # already flushed at acceptance.
                                self._interrupted_turn_pending = False
                                self._intake_quarantined = False
                            else:
                                self._turn_complete = True

                            full_in = " ".join(in_buf).strip()
                            if full_in:
                                self.ui.write_log(f"You: {full_in}")
                                if not input_approval_handled and self._is_explicit_approval(full_in):
                                    self._mark_human_confirmed()
                            in_buf = []
                            input_approval_handled = False

                            full_out = " ".join(out_buf).strip()
                            if full_out:
                                self.ui.write_log(f"Friday: {full_out}")
                            out_buf = []



                            self._update_rolling(full_in, full_out)

                            if full_in and len(full_in) > 5:
                                threading.Thread(
                                    target=_update_memory_async,
                                    args=(full_in, full_out),
                                    daemon=True
                                ).start()

                            # Persist a rolling summary every ~10 turns so a
                            # restart never wipes long-run context entirely.
                            with self._phase_lock:
                                n_turns = self._roll_turns
                            if n_turns >= 10:
                                self._persist_rolling_summary()

                    if response.tool_call:
                        self._note_activity()
                        # Close the Live mic gate for the whole tool execution
                        # window (e.g. youtube_video taking ~10 s): only the
                        # local wake detector listens, so external app audio or
                        # room chatter cannot produce phantom interruptions.
                        self._arm_wake_turn_gate("tool-call")
                        # Live can emit a tool call before turn_complete. Arm an
                        # exact spoken affirmation before dispatch, not afterward.
                        if not input_approval_handled and self._is_explicit_approval(" ".join(in_buf)):
                            self._mark_human_confirmed()
                            input_approval_handled = True
                        fn_responses = []
                        background = []
                        for fc in response.tool_call.function_calls:
                            call_id = getattr(fc, "id", None)
                            prior_generation = (
                                self._seen_tool_call_ids.get(call_id)
                                if isinstance(call_id, str) else None
                            )
                            if not self._claim_live_tool_call(fc):
                                print(f"[FRIDAY] ⏭ duplicate Live tool call suppressed: {fc.name}")
                                duplicate_response = self._duplicate_live_tool_response(
                                    fc, prior_generation,
                                )
                                if duplicate_response is not None:
                                    fn_responses.append(duplicate_response)
                                continue
                            print(f"[FRIDAY] 📞 {fc.name}")
                            if fc.name in LONG_RUNNING_TOOLS:
                                background.append(fc)
                            else:
                                fn_responses.append(await self._execute_tool(fc))
                        if fn_responses:
                            await self._send_tool_response_clean(
                                self.session, fn_responses
                            )
                        for fc in background:
                            task = asyncio.create_task(
                                self._execute_tool_in_background(
                                    fc, self.session, self._session_generation,
                                )
                            )
                            self._background_tasks.add(task)
                            task.add_done_callback(self._background_tasks.discard)
                            call_id = getattr(fc, "id", None)
                            if isinstance(call_id, str) and call_id:
                                self._pending_background_tools[call_id] = task
                                task.add_done_callback(
                                    lambda _t, cid=call_id:
                                        self._pending_background_tools.pop(cid, None)
                                )
                        # ── Boş turn YOK — bu "Anladım." sorununu yaratıyordu ──

                    # Interruption discards pending provider tool calls; honour
                    # the cancellation before anything else can dispatch them.
                    cancellation = getattr(response, "tool_call_cancellation", None)
                    if cancellation is not None:
                        self._cancel_background_tool_calls(
                            getattr(cancellation, "ids", None)
                        )

        except asyncio.CancelledError:
            raise
        except Exception as e:
            from api_keys import safe_error_message
            print(f"[FRIDAY] ❌ Recv: {safe_error_message(e)}")
            raise

    def _claim_live_tool_call(self, fc) -> bool:
        """Claim one provider call ID before any tool side effect is dispatched.

        Retaining a bounded set across reconnects avoids replaying an in-flight
        or completed tool when an ID is repeated, without retaining args or
        other user data. Because ID reuse across fresh sessions is not verified,
        a matching ID is conservatively suppressed even if it may be legitimate.
        Calls without an ID cannot be deduplicated and currently fail open.
        """
        call_id = getattr(fc, "id", None)
        if not isinstance(call_id, str) or not call_id:
            return True
        if call_id in self._seen_tool_call_ids:
            self._seen_tool_call_ids.move_to_end(call_id)
            return False
        self._seen_tool_call_ids[call_id] = self._session_generation
        if len(self._seen_tool_call_ids) > 512:
            self._seen_tool_call_ids.popitem(last=False)
        return True

    def _duplicate_live_tool_response(self, fc, prior_generation):
        """Acknowledge a duplicate from an older session without re-running it."""
        if (prior_generation is None or prior_generation == self._session_generation
                or types is None):
            return None
        return types.FunctionResponse(
            id=fc.id,
            name=fc.name,
            response={
                "result": (
                    "Duplicate call suppressed; the original may have completed or may still "
                    "be running, and was not replayed."
                )
            },
        )

    async def _execute_tool_in_background(
        self,
        fc,
        session=None,
        session_generation=None,
    ) -> None:
        """Run a long tool without blocking receive; never cross session epochs.

        If the original session ends before dispatch starts, discard the pending
        request. If it ends while a side-effecting tool is running, allow that
        one execution to finish but never send its result into a replacement
        session or automatically replay the action.
        """
        session = self.session if session is None else session
        generation = self._session_generation if session_generation is None else session_generation
        send_lock = self._send_lock
        if (session is None or send_lock is None or not self._ready
                or self.session is not session or generation != self._session_generation):
            print(f"[FRIDAY] ⏭ {fc.name} discarded for an obsolete session")
            return
        try:
            fr = await self._execute_tool(fc)
            if (self.session is not session or self._session_generation != generation
                    or not self._ready):
                print(f"[FRIDAY] ⏭ {fc.name} finished after its session closed")
                return
            if (self.session is not session or self._session_generation != generation
                    or not self._ready):
                return
            # Flush stale mic PCM under ``_send_lock`` immediately before
            # submitting the tool result, so ambient noise or newly started
            # external audio cannot collide with Gemini's reply generation.
            async with send_lock:
                if (self.session is not session or self._session_generation != generation
                        or not self._ready):
                    return
                if (getattr(self, "_barge_in_mode", DEFAULT_BARGE_IN_MODE) == "wake_word"
                        and hasattr(self, "_barge_gate_lock")):
                    with self._barge_gate_lock:
                        self._wake_turn_gated = True
                        self._wake_gate_reason = "tool-response"
                    try:
                        dropped = self._flush_mic_queue()
                    except Exception:
                        dropped = 0
                    if dropped:
                        self._safe_put_control("audio_stream_end")
                await session.send_tool_response(function_responses=[fr])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            from api_keys import safe_error_message
            print(f"[FRIDAY] ⚠️ Background tool {fc.name} failed: {safe_error_message(exc)}")

    async def _await_ready_for_tool(self, timeout: float = None) -> None:
        """Wait for a reconnect to deliver a usable session before dispatching."""
        timeout = TOOL_READY_GRACE_S if timeout is None else timeout
        deadline = time.monotonic() + timeout
        while (self.session is None or self._send_lock is None) \
                and time.monotonic() < deadline:
            await asyncio.sleep(0.1)

    async def _play_audio(self):
        print("[FRIDAY] 🔊 Play started")
        if sd is None:
            print("[FRIDAY] ⚠️ sounddevice not available — audio output disabled")
            while True:
                chunk = await self.audio_in_queue.get()
                self.set_speaking(False)

        stream = None
        stream_stopped = False
        last_epoch = self._playback_epoch
        try:
            try:
                stream = sd.RawOutputStream(
                    samplerate=RECEIVE_SAMPLE_RATE,
                    channels=CHANNELS,
                    dtype="int16",
                    blocksize=CHUNK_SIZE,
                    latency=PLAYBACK_OUTPUT_LATENCY_S,
                )
            except TypeError:
                stream = sd.RawOutputStream(
                    samplerate=RECEIVE_SAMPLE_RATE,
                    channels=CHANNELS,
                    dtype="int16",
                    blocksize=CHUNK_SIZE,
                )
            stream.start()
            while True:
                # ── drain with a bounded wait ───────────────────────────────
                # The old loop blocked forever on the first `get()`, so once a
                # turn's audio had played out it could not notice that the
                # reply was over until the *next* turn produced a chunk: the
                # speaking flag and the audio ducking stayed engaged the whole
                # time in between. Waiting with a timeout lets the release run
                # between turns as well as within one.
                try:
                    chunk = await asyncio.wait_for(
                        self.audio_in_queue.get(),
                        timeout=SPEAKING_WATCHDOG_TICK_S,
                    )
                except asyncio.TimeoutError:
                    if self._playback_epoch != last_epoch:
                        if not stream_stopped:
                            await asyncio.to_thread(_abort_or_stop_stream, stream)
                            stream_stopped = True
                        last_epoch = self._playback_epoch
                    silent_for = (time.monotonic()
                                  - self._last_audio_write_ts)
                    if self._is_speaking and (
                            self._turn_complete
                            or _speech_should_release(
                                silent_for, self.audio_in_queue.empty())):
                        self._turn_complete = False
                        self.set_speaking(False)
                    continue

                # Epoch captured when the chunk left the queue: an accepted
                # interruption between dequeue and write makes it obsolete, so
                # it must never reach the device (the flush cannot see it
                # anymore).
                epoch = self._playback_epoch
                if epoch != last_epoch:
                    if not stream_stopped:
                        await asyncio.to_thread(_abort_or_stop_stream, stream)
                        stream_stopped = True
                    last_epoch = epoch
                if getattr(self.ui, "silent_mode", False):
                    self.set_speaking(False)
                    continue
                if not self._is_speaking:
                    self.set_speaking(True)
                self._last_play_ts = time.monotonic()
                if np is not None and self._last_play_ts - self._last_speaker_amp_ts >= 0.03:
                    try:
                        samples = np.frombuffer(chunk, dtype='<i2').astype(np.float32)
                        amp = min(1.0, float(np.sqrt(np.mean(samples * samples))) / 32768.0 * 3.0) if samples.size else 0.0
                    except (ValueError, TypeError):
                        amp = 0.0
                    self._last_speaker_amp_ts = self._last_play_ts
                    self.ui._dispatch(self.ui.bridge.setAmplitude, amp)
                if epoch != self._playback_epoch:
                    # Interruption was accepted while this chunk was in the
                    # dequeue→write window: drop it, never replay it.
                    continue

                if not chunk:
                    continue
                if stream_stopped:
                    await asyncio.to_thread(stream.start)
                    stream_stopped = False

                total_slices = max(
                    1,
                    (len(chunk) + PLAYBACK_SLICE_BYTES - 1) // PLAYBACK_SLICE_BYTES,
                )
                aborted = False
                for slice_idx, offset in enumerate(
                    range(0, len(chunk), PLAYBACK_SLICE_BYTES)
                ):
                    if (epoch != self._playback_epoch
                            or getattr(self.ui, "silent_mode", False)):
                        if not stream_stopped:
                            await asyncio.to_thread(_abort_or_stop_stream, stream)
                            stream_stopped = True
                        last_epoch = self._playback_epoch
                        aborted = True
                        break
                    slice_bytes = chunk[offset:offset + PLAYBACK_SLICE_BYTES]
                    if len(slice_bytes) >= 6 and not self.ui.muted:
                        self._echo_guard.push_render_pcm(slice_bytes)
                    await asyncio.to_thread(stream.write, slice_bytes)
                    self._last_audio_write_ts = time.monotonic()
                    if epoch != self._playback_epoch:
                        if not stream_stopped:
                            await asyncio.to_thread(_abort_or_stop_stream, stream)
                            stream_stopped = True
                        last_epoch = self._playback_epoch
                        aborted = True
                        print(
                            f"[Audio] ⏹ Aborted active playback after "
                            f"{slice_idx + 1}/{total_slices} slice(s) "
                            f"(epoch {epoch}->{self._playback_epoch})"
                        )
                        break

                if aborted:
                    continue

                # Release only after the queue has been *continuously* empty
                # for the grace period. A single `.empty()` sample is true
                # between every chunk at the network's natural pacing, which
                # is what truncated replies mid-sentence.
                if (epoch == self._playback_epoch
                        and self._turn_complete
                        and self.audio_in_queue.empty()):
                    deadline = time.monotonic() + AUDIO_END_GRACE_S
                    while (time.monotonic() < deadline
                           and self.audio_in_queue.empty()):
                        await asyncio.sleep(0.02)
                    if (epoch == self._playback_epoch
                            and self.audio_in_queue.empty()):
                        self._turn_complete = False
                        self.set_speaking(False)
        except Exception as e:
            print(f"[FRIDAY] ⚠️ Audio output failed ({e}) — running in silent mode")
            self.ui.write_log(f"SYS: Speaker unavailable ({str(e)[:60]}).")
            self.set_speaking(False)
            while True:
                chunk = await self.audio_in_queue.get()
                self.set_speaking(False)
        finally:
            self.set_speaking(False)
            self._echo_guard.reset_reference()
            if stream:
                _abort_or_stop_stream(stream)
                try:
                    stream.close()
                except Exception:
                    pass

    async def run(self):
        self._loop = asyncio.get_running_loop()
        backoff = 3.0

        while True:
            client = None
            lease = None
            failure = None
            connected_at = None
            stop_after_failure = False
            key_manager = None
            try:
                import api_keys as key_manager

                # The sole reconnect loop always obtains a fresh, eligible
                # credential and client; changing a configured key never
                # mutates an already-authenticated Live socket.
                self._maybe_autostart_wake_word()
                try:
                    lease = key_manager.acquire_key(model=LIVE_MODEL)
                except KeyError:
                    msg = ("No Gemini API key configured. Open "
                           "config/api_keys.json and add gemini_api_key.")
                    log(msg, level="ERROR")
                    self.ui.write_log(f"SYS: {msg}")
                    self.ui.set_state("THINKING")
                    self.ui.set_connecting(False)
                    await asyncio.sleep(5)
                    continue
                except key_manager.FailoverUnavailableError as unavailable:
                    wait = unavailable.retry_after
                    wait = 5.0 if wait is None else max(0.5, min(float(wait), 60.0))
                    summary = key_manager.safe_error_message(unavailable)
                    log(f"Live connection deferred: {summary}", level="WARN")
                    self.ui.write_log(f"SYS: AI service temporarily unavailable; retrying shortly.")
                    self.ui.set_connecting(False)
                    await asyncio.sleep(wait)
                    continue

                client = key_manager.create_client(lease.key, api_version="v1beta")
                # Client construction is synchronous; yield once so a queued
                # shutdown/cancellation is observed before starting a socket.
                await asyncio.sleep(0)
                print("[FRIDAY] 🔌 Connecting...")
                if not (self._wake_mode_active and not self._awake):
                    self.ui.set_state("THINKING")
                else:
                    self._ui_enter_standby()
                self.ui.set_connecting(True)
                config = self._build_config()

                async with (
                    client.aio.live.connect(model=LIVE_MODEL, config=config) as session,
                    asyncio.TaskGroup() as tg,
                ):
                    key_manager.report_api_success(lease)
                    connected_at = time.monotonic()
                    self._session_generation += 1
                    self._interrupted_render_tail = False
                    self._echo_guard.reset_session()
                    self._barge_preroll.clear()
                    self._last_barge_flush_preroll = False
                    ring = getattr(self, "_wake_ring", None)
                    if ring is not None:
                        ring.clear()
                    self._barge_in_mode = getattr(
                        self, "_barge_in_mode", DEFAULT_BARGE_IN_MODE)
                    gate_lock = getattr(self, "_barge_gate_lock", None)
                    if gate_lock is not None:
                        with gate_lock:
                            self._wake_command_pending = False
                            self._wake_turn_gated = False
                            self._wake_gate_reason = ""
                            self._post_tts_guard_until = 0.0
                            self._stale_playback_until = 0.0
                            self._local_wake_interrupted = False
                            self._unexpected_interruptions = 0
                    self._set_wake_context(speaking=False)
                    self._turn_complete   = False
                    with self._barge_lock:
                        self._echo_ref = 0.0
                        self._speech_started_at = 0.0
                    self.session        = session
                    self._loop          = asyncio.get_running_loop()
                    self._send_lock     = asyncio.Lock()
                    self.audio_in_queue = asyncio.Queue()
                    self.out_queue      = asyncio.Queue(maxsize=64)
                    self._ready         = True

                    log("Gemini session CONNECTED")
                    print("[FRIDAY] ✅ Connected.")
                    self.ui.set_connection(True)
                    self.ui.set_persona(*self._persona_info())
                    self._note_activity()
                    # Reconnects keep a sleeping session asleep: no LISTENING,
                    # no orb pulse, no mic forwarding until a real wake event.
                    self._sync_ui_state()
                    if self._wake_mode_active:
                        self.ui.write_log("SYS: Friday on standby — say 'Hey Friday'.")
                    else:
                        self.ui.write_log("SYS: Friday online.")

                    tg.create_task(self._send_realtime())
                    tg.create_task(self._listen_audio())
                    tg.create_task(self._receive_audio())
                    tg.create_task(self._play_audio())
                    tg.create_task(self._watch_speaking())
                    tg.create_task(self._watch_wake_idle())
                    tg.create_task(self._scheduler_loop())
                    tg.create_task(self._monitor_loop())

            except asyncio.CancelledError:
                # Cancellation is control flow, not a provider failure. Release
                # any half-open single-flight lease without rotating credentials
                # or retrying/replaying pending input.
                if key_manager is not None and lease is not None:
                    key_manager.release_lease(lease)
                raise
            except Exception as error:
                error_text = str(error)  # inspected only for the existing schema guard
                error_code = getattr(error, "code", None) or getattr(error, "status", None)
                schema_failure = (
                    str(error_code) == "1007"
                    and any(marker in error_text.lower() for marker in
                            ("bidigeneratecontentrequest", "missing field", "invalid frame payload"))
                ) or (
                    "1007" in error_text
                    and any(marker in error_text.lower() for marker in
                            ("bidigeneratecontentrequest", "missing field", "invalid frame payload"))
                )
                if key_manager is None:
                    import api_keys as key_manager
                failure = key_manager.report_api_failure(lease, error)
                terminal_categories = {
                    "invalid_request", "model_not_found", "not_found", "project_permission",
                    "billing", "safety_rejection", "cancelled",
                }
                if schema_failure:
                    message = ("Fatal Gemini Live setup schema error (1007). "
                               "FRIDAY will not reconnect-loop; validate TOOL_DECLARATIONS "
                               "against google-genai Schema (ARRAY fields need items).")
                    log(message, level="ERROR")
                    self.ui.write_log(f"SYS: {message}")
                    self.ui.set_connecting(False)
                    stop_after_failure = True
                else:
                    log(f"Session error: {failure.summary}", level="ERROR")
                    print(f"[FRIDAY] ⚠️ {failure.summary}")
                    if failure.category in terminal_categories:
                        self.ui.write_log(f"SYS: {failure.summary}")
                        stop_after_failure = True

            finally:
                self._ready = False
                self.session = None
                self.out_queue = None
                self.audio_in_queue = None
                self._session_generation += 1
                try:
                    self.set_speaking(False)
                except Exception:
                    pass
                try:
                    self.ui.set_connection(False)
                    self.ui.set_connecting(False)
                    if self._wake_mode_active and not self._awake:
                        self._ui_enter_standby()
                    else:
                        self.ui.set_state("THINKING")
                except Exception:
                    pass

                # Long-running tool coroutines belong to their original session.
                # Cancellation prevents stale responses entering a new one; a
                # worker thread already executing is not replayed automatically.
                pending_tasks = [task for task in tuple(self._background_tasks) if not task.done()]
                for task in pending_tasks:
                    task.cancel()
                if pending_tasks:
                    await asyncio.gather(*pending_tasks, return_exceptions=True)
                self._background_tasks.clear()
                self._pending_background_tools.clear()
                # The next session must start with a clean intake: no stale
                # quarantine, no pending interrupted-turn bookkeeping.
                self._intake_quarantined = False
                self._interrupted_turn_pending = False
                ring = getattr(self, "_wake_ring", None)
                if ring is not None:
                    ring.clear()
                gate_lock = getattr(self, "_barge_gate_lock", None)
                if gate_lock is not None:
                    with gate_lock:
                        self._wake_command_pending = False
                        self._wake_turn_gated = False
                        self._wake_gate_reason = ""
                        self._stale_playback_until = 0.0
                        self._local_wake_interrupted = False

                if client is not None and key_manager is not None:
                    await key_manager.close_async_client(client)

            if stop_after_failure:
                return
            if connected_at is not None and time.monotonic() - connected_at >= 60.0:
                backoff = 3.0
            delay = random.uniform(max(0.5, backoff * 0.8), min(60.0, backoff * 1.2))
            if (failure is not None
                    and failure.category in {"rate_limited", "daily_quota", "provider_unavailable",
                                             "network_error", "request_timeout"}
                    and failure.retry_after_s is not None):
                delay = max(delay, min(float(failure.retry_after_s), 60.0))
            log(f"Session lost — reconnecting in {delay:.1f}s", level="WARN")
            print(f"[FRIDAY] 🔄 Reconnecting in {delay:.1f}s...")
            await asyncio.sleep(delay)
            backoff = min(backoff * 2, 60.0)



def _tk_exception_handler(exc_type, exc_value, tb):
    """Suppress the noisy 'Exception in callback' block when the user
    presses Ctrl+C mid-draw; real errors still print normally."""
    if isinstance(exc_value, KeyboardInterrupt):
        return
    traceback.print_exception(exc_type, exc_value, tb)


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description='FRIDAY voice assistant')
    parser.add_argument('--headless', action='store_true', help='Run without showing the native island or tray')
    parser.add_argument('--minimized', action='store_true', help='Start with the HUD hidden')
    args = parser.parse_args(argv)
    _ensure_core_deps()
    log_file = setup_logger(BASE_DIR)
    log(f"Base dir: {BASE_DIR}\nLog file: {log_file}")
    ui = make_ui('face.png', headless=args.headless)
    if args.minimized and not args.headless:
        ui.hud.hide()
    task_ref = {}
    task_lock = threading.Lock()

    def runner():
        ui.wait_for_api_key()
        if ui._closed.is_set(): return
        friday = FridayLive(ui)
        if not args.headless:
            ui.root.after(0, friday.attach_tray)
        async def run_voice():
            with task_lock:
                task_ref['loop'] = asyncio.get_running_loop()
                task_ref['task'] = asyncio.current_task()
            if ui._closed.is_set(): return
            await friday.run()
        try:
            asyncio.run(run_voice())
        except asyncio.CancelledError:
            pass
        except Exception:
            traceback.print_exc()
            ui.write_log('ERR: The assistant stopped unexpectedly.')

    worker = threading.Thread(target=runner, daemon=True, name='FridayVoice')
    worker.start()
    ui.root.report_callback_exception = _tk_exception_handler
    try:
        ui.root.mainloop()
    except KeyboardInterrupt:
        ui.quit()
    finally:
        ui._closed.set()
        with task_lock:
            loop, task = task_ref.get('loop'), task_ref.get('task')
            if loop and task and not loop.is_closed():
                loop.call_soon_threadsafe(task.cancel)
        worker.join(timeout=3)
        try:
            from actions.system_tray import stop as stop_tray
            stop_tray()
        except Exception:
            pass


def is_windows_admin() -> bool:
    """Return True if the current process has Windows Administrator privileges."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def relaunch_as_admin(argv=None, *, executable=None, working_dir=None) -> bool:
    """Relaunch FRIDAY with Windows UAC elevation via ShellExecuteW('runas')."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        import subprocess
        from ctypes import wintypes

        raw_args = list(sys.argv[1:] if argv is None else argv)
        forwarded = [a for a in raw_args if a not in ("--elevated", "--no-admin")]
        forwarded.append("--elevated")

        exe = str(executable or sys.executable)
        if getattr(sys, "frozen", False):
            params = subprocess.list2cmdline(forwarded)
        else:
            script_path = str(Path(__file__).resolve())
            params = subprocess.list2cmdline([script_path, *forwarded])

        workdir = str(working_dir or Path(__file__).resolve().parent)

        shell32 = ctypes.windll.shell32
        shell32.ShellExecuteW.argtypes = [
            wintypes.HWND,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            ctypes.c_int,
        ]
        shell32.ShellExecuteW.restype = ctypes.c_void_p

        rc = shell32.ShellExecuteW(None, "runas", exe, params, workdir, 1)
        rc_val = int(rc) if rc is not None else 0
        return rc_val > 32
    except Exception:
        return False


def ensure_admin_if_needed(argv=None) -> bool:
    """Ensure FRIDAY runs as Administrator on Windows; return True if parent should exit."""
    import os

    args_list = list(sys.argv[1:] if argv is None else argv)
    if sys.platform != "win32":
        return False
    if is_windows_admin():
        return False
    if "--no-admin" in args_list or "--elevated" in args_list:
        return False
    if os.environ.get("FRIDAY_NO_ADMIN", "").strip().lower() in ("1", "true", "yes"):
        return False
    if "PYTEST_CURRENT_TEST" in os.environ:
        return False

    if relaunch_as_admin(args_list):
        print("[FRIDAY] 🛡️ Relaunching with Administrator privileges...")
        return True
    print("[FRIDAY] ⚠️ Administrator elevation declined or unavailable — continuing as standard user.")
    return False


def _graceful_shutdown(ui) -> None:
    """Request an orderly UI shutdown."""
    ui.quit()


if __name__ == "__main__":
    if ensure_admin_if_needed():
        sys.exit(0)
    sys.argv = [sys.argv[0], *[a for a in sys.argv[1:] if a not in ("--elevated", "--no-admin")]]
    main()
