"""Wake-word-gated barge-in: AEC, single-stream fan-out, ring buffer & state.

Synthetic, hardware-free regression tests for the replacement of open-mic
barge-in during AI playback:

1. Background noise / another person speaking while FRIDAY plays does NOT
   reach Gemini Live and cannot interrupt the response.
2. "Hey Friday" during playback immediately flushes playback, cancels the
   active turn, and transitions cleanly to listening.
3. "Hey Friday, <command>" in one breath preserves <command> via the rolling
   PCM ring with zero clipped syllables and no stream reopen.
4. FRIDAY saying its own wake phrase through the speakers does NOT self-trigger
   the local detector (playback-reference AEC + tightened playback threshold).
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from unittest.mock import MagicMock

import numpy as np
import pytest

import main
import actions.wake_word as ww


# ─────────────────────────────────────────────────────────────────────────────
# Test doubles
# ─────────────────────────────────────────────────────────────────────────────

def _live(*, muted: bool = False):
    ui = MagicMock()
    ui.muted = muted
    ui.silent_mode = False
    ui._dispatch.side_effect = lambda fn, *args, **kwargs: fn(*args, **kwargs)
    live = main.FridayLive(ui)
    live._loop = live._send_lock = object()
    live._barge_in_mode = "wake_word"
    return live


def _frame(rms: float, *, seed: int = 0, n: int = main.CHUNK_SIZE) -> np.ndarray:
    rng = np.random.default_rng(seed)
    noise = rng.normal(0.0, 1.0, n).astype(np.float64)
    noise /= np.sqrt(np.mean(noise ** 2)) or 1.0
    return np.clip(np.rint(noise * rms * 32768), -32768, 32767).astype(np.int16)


def _to_i16(samples) -> np.ndarray:
    return np.clip(np.rint(np.asarray(samples, dtype=np.float64) * 32768),
                   -32768, 32767).astype(np.int16)


def _synth_tone(seconds: float, freq: float = 220.0, sr: int = 24000,
                rms: float = 0.15) -> np.ndarray:
    n = int(seconds * sr)
    t = np.arange(n) / sr
    sig = np.sin(2 * np.pi * freq * t) * np.sqrt(2.0) * rms
    return _to_i16(sig)


class _InputStream:
    def __init__(self, **kwargs):
        self.callback = kwargs["callback"]

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class ExternalWakeEngine:
    """Duck-typed external-feed wake engine with deterministic detection."""

    def __init__(self):
        self._running = True
        self.available = True
        self.fed_frames: list[np.ndarray] = []
        self.contexts: list[bool] = []
        self.on_detect = None

    def enable_external_feed(self, enabled: bool = True):
        self.external_feed = bool(enabled)

    def feed_external(self, block):
        self.fed_frames.append(np.asarray(block, dtype=np.int16))

    def set_context(self, *, speaking: bool = False):
        self.contexts.append(bool(speaking))

    def pause(self):
        raise AssertionError("external-feed engine must never be paused by _wake_up")

    def resume(self):
        raise AssertionError("external-feed engine must never be resumed")


async def _mic_stream(monkeypatch, live, engine=None):
    opened = []

    class FakeSD:
        @staticmethod
        def InputStream(**kwargs):
            stream = _InputStream(**kwargs)
            opened.append(stream)
            return stream

    monkeypatch.setattr(main, "sd", FakeSD)
    monkeypatch.setattr(main, "_wake_recording_active", lambda: False)
    if engine is not None:
        live._wake_engine = engine
        live._wake_external_feed = True
        live._wake_mode_active = True
        live._awake = True
    live.out_queue = asyncio.Queue(maxsize=256)
    task = asyncio.create_task(live._listen_audio())
    for _ in range(500):
        if opened:
            break
        await asyncio.sleep(0.001)
    assert opened, "mic stream never opened"
    return task, opened[0], opened


async def _drain(count: int = 6):
    for _ in range(count):
        await asyncio.sleep(0)


def _audio_messages(live) -> list[bytes]:
    return [msg["data"] for msg in list(live.out_queue._queue) if "data" in msg]


def _control_messages(live) -> list[str]:
    return [msg["control"] for msg in list(live.out_queue._queue) if "control" in msg]


# ─────────────────────────────────────────────────────────────────────────────
# 1. Rolling PCM ring
# ─────────────────────────────────────────────────────────────────────────────

def test_ring_buffer_keeps_newest_audio_in_chronological_order():
    ring = main._WakeRingBuffer(max_seconds=0.5)
    for i in range(20):
        ring.push(bytes([i]) * main.CHUNK_SIZE)
    tail = ring.tail(0.25)
    assert len(tail) == int(round(0.25 * main.WAKE_RING_BYTES_PER_S))
    # Chronological order inside the tail (no reversal, no dropped frames).
    stream = b"".join(bytes([i]) * main.CHUNK_SIZE for i in range(20))
    assert stream.endswith(tail)
    assert ring.total_bytes <= int(round(0.5 * main.WAKE_RING_BYTES_PER_S))
    ring.clear()
    assert ring.tail(0.25) == b"" and ring.total_bytes == 0


def test_ring_buffer_concurrent_push_and_tail_never_corrupt():
    ring = main._WakeRingBuffer(max_seconds=0.5)
    stop = threading.Event()

    def producer():
        while not stop.is_set():
            ring.push(b"A" * main.CHUNK_SIZE)

    t = threading.Thread(target=producer, daemon=True)
    t.start()
    for _ in range(50):
        data = ring.tail(0.1)
        assert len(data) <= int(round(0.1 * main.WAKE_RING_BYTES_PER_S)) + main.CHUNK_SIZE
        assert set(data) <= {ord("A")}
        time.sleep(0.001)
    stop.set()
    t.join(timeout=2)


# ─────────────────────────────────────────────────────────────────────────────
# 2. Playback-reference AEC
# ─────────────────────────────────────────────────────────────────────────────

def test_cancel_echo_removes_speaker_bleed_but_preserves_near_end_speech():
    guard = main._EchoGuard(threading.Lock())
    # 24 kHz playback reference (0.5 s of tonal "Friday-like" audio)
    render = _synth_tone(0.5, freq=310.0, sr=24000, rms=0.14)
    for i in range(0, len(render), main.PLAYBACK_SLICE_BYTES):
        guard.push_render_pcm(render[i:i + main.PLAYBACK_SLICE_BYTES].tobytes())
    assert guard.has_active_reference()

    # Mic hears the speaker echo (scaled) plus an independent near-end voice.
    echo_16k = _synth_tone(0.064, freq=310.0, sr=16000, rms=0.12)
    near_end = _frame(0.06, seed=77)
    mic = _to_i16(echo_16k.astype(np.float64) / 32768.0
                  + near_end.astype(np.float64) / 32768.0)

    cleaned = guard.cancel_echo(mic.astype(np.float32) / 32768.0, mic)
    assert isinstance(cleaned, np.ndarray)
    echo_only = guard.cancel_echo(echo_16k.astype(np.float32) / 32768.0, echo_16k)
    echo_rms = float(np.sqrt(np.mean(echo_16k.astype(np.float64) ** 2)))
    cleaned_echo_rms = float(np.sqrt(np.mean(echo_only.astype(np.float64) ** 2)))
    assert cleaned_echo_rms < echo_rms * 0.5, "speaker bleed was not suppressed"
    # Near-end speech must survive the subtraction.
    corr = float(np.dot(cleaned.astype(np.float64), near_end.astype(np.float64))
                 / (np.linalg.norm(cleaned.astype(np.float64)) * np.linalg.norm(near_end.astype(np.float64)) + 1e-9))
    assert corr > 0.5, "near-end command audio was cancelled along with echo"
    assert guard.stats()["echo_cancelled_frames"] >= 2


def test_cancel_echo_passes_through_without_render_reference():
    guard = main._EchoGuard(threading.Lock())
    mic = _frame(0.08, seed=3)
    assert guard.cancel_echo(mic.astype(np.float32) / 32768.0, mic) is mic
    guard.push_render_pcm(_synth_tone(0.1, sr=24000, rms=0.1).tobytes())
    guard._last_render_ts = time.monotonic() - main.BARGE_IN_REF_ACTIVE_TTL_S - 1.0
    assert guard.cancel_echo(mic.astype(np.float32) / 32768.0, mic) is mic


# ─────────────────────────────────────────────────────────────────────────────
# 3. End-to-end wake-word-gated barge-in
# ───────────────────<arg_value:6124c78e># ─────────────────────────────────────────────────────────────────────────────

def test_background_noise_and_other_speech_during_speaking_do_not_interrupt(monkeypatch):
    """Requirement 1: room noise and another person talking never interrupt."""
    async def scenario():
        live = _live()
        engine = ExternalWakeEngine()
        task, stream, opened = await _mic_stream(monkeypatch, live, engine)
        live.audio_in_queue = asyncio.Queue()
        live.audio_in_queue.put_nowait(b"reply-1")
        live.audio_in_queue.put_nowait(b"reply-2")
        live.set_speaking(True)
        await _drain()
        assert _control_messages(live) == ["audio_stream_end"]
        assert _audio_messages(live) == []
        epoch = live._playback_epoch

        render = _synth_tone(0.5, freq=240.0, sr=24000, rms=0.14)
        live._echo_guard.push_render_pcm(render.tobytes())
        for seed, rms in ((1, 0.005), (2, 0.15), (3, 0.25), (4, 0.09)):
            stream.callback(_frame(rms, seed=seed), main.CHUNK_SIZE, None, None)
            await _drain()
            assert live._playback_epoch == epoch
            assert live._is_speaking is True

        assert _audio_messages(live) == [], "ambient audio reached Gemini Live"
        assert len(opened) == 1, "mic stream was reopened during playback"
        assert len(engine.fed_frames) == 4, "wake detector was not active during playback"
        assert engine.contexts == [True]
        assert live.audio_in_queue.qsize() == 2, "playback queue was flushed by noise"
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


def test_wake_word_during_speaking_flushes_playback_and_transitions_to_listening(monkeypatch):
    """Requirement 2: wake word stops playback, cancels turn, opens mic."""
    async def scenario():
        live = _live()
        engine = ExternalWakeEngine()
        task, stream, _ = await _mic_stream(monkeypatch, live, engine)
        live.session = object()
        live._ready = True
        live.audio_in_queue = asyncio.Queue()
        for i in range(5):
            live.audio_in_queue.put_nowait(f"chunk-{i}".encode())
        live.set_speaking(True)
        await _drain()
        epoch = live._playback_epoch
        assert live._current_phase() == main.PHASE_SPEAKING

        # Provider may still deliver stale audio from the cancelled turn.
        live._stale_playback_until = time.monotonic() + 0.5
        assert live._stale_playback_active() is True

        # Wake detection fires on the local detector's callback thread.
        result = []
        worker = threading.Thread(target=lambda: result.append(live._on_wake_detect()))
        worker.start()
        worker.join(timeout=2)
        assert result == [True]
        await _drain()

        assert live._playback_epoch == epoch + 1
        assert live.audio_in_queue.empty(), "obsolete playback was not flushed"
        assert live._is_speaking is False
        assert live._current_phase() == main.PHASE_WAKE_INTERRUPTING
        assert live._wake_command_pending is True
        assert live._stale_playback_active() is True
        assert engine.contexts == [True, False]

        # First post-wake mic frame flushes the ring tail and publishes LISTENING.
        stream.callback(_frame(0.05, seed=9), main.CHUNK_SIZE, None, None)
        await _drain()
        assert live._wake_command_pending is False
        assert live._current_phase() == main.PHASE_LISTENING
        assert len(_audio_messages(live)) >= 2  # ring tail + live frame

        # Provider `interrupted` confirms the cancellation without quarantining
        # the fresh command turn.
        live._accept_interruption(quarantine=False)
        assert live._stale_playback_active() is False
        assert live._intake_quarantined is False
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


def test_wake_word_one_breath_preserves_command_without_clipping(monkeypatch):
    """Requirement 3: continuous 'Hey Friday, open Chrome' loses no syllables."""
    async def scenario():
        live = _live()
        engine = ExternalWakeEngine()
        task, stream, opened = await _mic_stream(monkeypatch, live, engine)
        live.set_speaking(True)
        await _drain()
        while live.out_queue.qsize():
            live.out_queue.get_nowait()

        # Frames captured while FRIDAY speaks: tail of "Friday" + command in
        # the same breath. None of these reached Gemini before the wake word.
        breath = [_frame(0.05, seed=100 + i) for i in range(6)]
        for frame in breath:
            stream.callback(frame, main.CHUNK_SIZE, None, None)
            await _drain()
        assert _audio_messages(live) == []
        assert len(opened) == 1

        live._on_wake_interrupt()
        await _drain()
        # Subsequent frames of the same command continue without reopening mic.
        tail_cmd = [_frame(0.05, seed=200 + i) for i in range(4)]
        for frame in tail_cmd:
            stream.callback(frame, main.CHUNK_SIZE, None, None)
            await _drain()

        delivered = b"".join(_audio_messages(live))
        # The full post-wake command (and the tail of "Friday") is contiguous:
        # the last 4 frames are exactly the live command frames, preceded by
        # the ring tail that arrived right at the wake interrupt.
        expected_tail = b"".join(f.tobytes() for f in tail_cmd)
        assert delivered.endswith(expected_tail)
        assert len(delivered) >= len(expected_tail) + int(WAKE_TAIL_MIN_S * main.WAKE_RING_BYTES_PER_S)
        assert len(opened) == 1, "mic stream reopened on wake interrupt"
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


WAKE_TAIL_MIN_S = 0.20


def test_friday_saying_friday_in_its_own_output_does_not_self_interrupt(monkeypatch):
    """Requirement 4: speaker bleed carrying 'Friday' cannot self-trigger."""
    async def scenario():
        live = _live()
        engine = ExternalWakeEngine()
        task, stream, _ = await _mic_stream(monkeypatch, live, engine)
        render = _synth_tone(1.0, freq=330.0, sr=24000, rms=0.15)
        live.set_speaking(True)
        for i in range(0, len(render), main.PLAYBACK_SLICE_BYTES):
            live._echo_guard.push_render_pcm(
                render[i:i + main.PLAYBACK_SLICE_BYTES].tobytes())
        await _drain()

        # Simulate a wake detector that would fire on the raw echo (FRIDAY
        # pronouncing its own name), but not on the AEC-cleaned residual.
        def feed_external(block):
            arr = np.asarray(block, dtype=np.float64)
            corr = float(np.corrcoef(arr, echo.astype(np.float64))[0, 1])
            if corr < 0.5:  # cleaned frame no longer matches the speaker echo
                live._on_wake_detect()

        engine.feed_external = feed_external
        echo = _synth_tone(0.064, freq=330.0, sr=16000, rms=0.13)
        stream.callback(echo, main.CHUNK_SIZE, None, None)
        await _drain()
        assert live._playback_epoch == 0
        assert live._is_speaking is True
        assert live._wake_interrupt_eligible() is True  # detector still armed
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


# ─────────────────────────────────────────────────────────────────────────────
# 4. Edge cases, config & state machine
# ─────────────────────────────────────────────────────────────────────────────

def test_standby_wake_replays_ring_tail_without_reopening_mic(monkeypatch):
    """Idle/standby wake uses the same ring handoff as playback barge-in."""
    async def scenario():
        live = _live()
        engine = ExternalWakeEngine()
        task, stream, opened = await _mic_stream(monkeypatch, live, engine)
        live._awake = False
        live._wake_mode_active = True
        live._ready = True
        live.session = object()
        live.ui.invoke = MagicMock()
        live.ui.set_standby = MagicMock()

        breath = [_frame(0.05, seed=300 + i) for i in range(4)]
        for frame in breath:
            stream.callback(frame, main.CHUNK_SIZE, None, None)
            await _drain()
        assert _audio_messages(live) == []

        assert live._on_wake_detect() is None  # standby path, not an interrupt
        assert live._awake is True
        assert live._wake_command_pending is True
        stream.callback(breath[-1], main.CHUNK_SIZE, None, None)
        await _drain()
        delivered = b"".join(_audio_messages(live))
        assert delivered.endswith(breath[-1].tobytes())
        assert len(delivered) >= int(0.20 * main.WAKE_RING_BYTES_PER_S)
        assert len(opened) == 1
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


def test_post_tts_guard_blocks_background_chatter_then_opens_mic(monkeypatch):
    async def scenario():
        live = _live()
        engine = ExternalWakeEngine()
        task, stream, _ = await _mic_stream(monkeypatch, live, engine)
        live.set_speaking(True)
        await _drain()
        live.set_speaking(False)
        await _drain()
        assert live._post_tts_guard_until > time.monotonic()

        stream.callback(_frame(0.20, seed=11), main.CHUNK_SIZE, None, None)
        await _drain()
        assert _audio_messages(live) == [], "chatter right after TTS leaked to Live"
        assert engine.fed_frames  # wake detector stays armed during the guard

        with live._barge_gate_lock:
            live._post_tts_guard_until = 0.0
        stream.callback(_frame(0.20, seed=12), main.CHUNK_SIZE, None, None)
        await _drain()
        assert len(_audio_messages(live)) == 1
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


@pytest.mark.parametrize("mode,forwards_during_speaking", [
    ("wake_word", False), ("open_mic", True), ("disabled", False),
])
def test_barge_in_mode_toggle(monkeypatch, mode, forwards_during_speaking):
    async def scenario():
        live = _live()
        engine = ExternalWakeEngine()
        task, stream, _ = await _mic_stream(monkeypatch, live, engine)
        live._barge_in_mode = mode
        live.set_speaking(True)
        live._echo_ref = 0.02
        await _drain()
        while live.out_queue.qsize():
            live.out_queue.get_nowait()
        stream.callback(_frame(0.15, seed=21), main.CHUNK_SIZE, None, None)
        await _drain()
        assert bool(_audio_messages(live)) is forwards_during_speaking
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


def test_voice_identity_toggle_gates_wake_interrupts(monkeypatch):
    live = _live()
    live._wake_voice_identity = True
    live._voice_matcher = MagicMock()
    live._voice_matcher.identify.return_value = (None, 0.2)
    monkeypatch.setattr("actions.friday_wake._embed", lambda frame: np.ones(4, dtype=np.float32))
    assert live._wake_voice_allowed(_frame(0.05)) is False

    live._voice_matcher.identify.return_value = ("primary", 0.95)
    assert live._wake_voice_allowed(_frame(0.05)) is True

    # Disabled by default → all voices allowed.
    live._wake_voice_identity = False
    live._voice_matcher.identify.return_value = (None, 0.2)
    assert live._wake_voice_allowed(_frame(0.05)) is True


def test_wake_context_tightens_threshold_and_cooldown(tmp_path, monkeypatch):
    monkeypatch.setattr(ww, "MODELS_DIR", tmp_path)
    service = ww.WakeWordService()
    service._threshold = 0.50
    service._cooldown_s = 0.4
    service._base_threshold = 0.50
    service.set_context(speaking=True)
    assert service._threshold == pytest.approx(0.50 + ww.WAKE_INTERRUPT_THRESHOLD_DELTA)
    assert service._effective_cooldown >= main.WAKE_INTERRUPT_COOLDOWN_S
    service.set_context(speaking=False)
    assert service._threshold == pytest.approx(0.50)
    assert service._effective_cooldown == pytest.approx(0.4)


def test_external_feed_service_does_not_open_a_microphone(monkeypatch):
    monkeypatch.setattr(ww, "_EXTERNAL_FEED", False)
    service = ww.WakeWordService()
    service.enable_external_feed(True)
    monkeypatch.setattr(ww, "_get_oww", lambda: MagicMock())
    service._model = MagicMock()
    opened = []

    class FakeSD:
        @staticmethod
        def InputStream(**kwargs):
            opened.append(kwargs)
            return MagicMock()

    monkeypatch.setattr(ww, "_sd", lambda: FakeSD)
    assert "active" in service.start()
    time.sleep(0.05)
    assert opened == [], "external-feed service opened a competing mic stream"
    service.stop()


def test_barge_in_mode_persists_and_normalizes(tmp_path, monkeypatch):
    monkeypatch.setattr(ww, "MODELS_DIR", tmp_path)
    assert ww.get_barge_in_mode() == "wake_word"
    assert "open_mic" in ww.set_barge_in_mode("open-mic")
    assert ww.get_barge_in_mode() == "open_mic"
    assert ww.set_barge_in_mode("nonsense").startswith("Unknown barge-in mode")
    assert ww.get_barge_in_mode() == "open_mic"
    assert (tmp_path / "wake_word.json").exists()
    assert json.loads((tmp_path / "wake_word.json").read_text())["barge_in_mode"] == "open_mic"


def test_realtime_input_config_is_conservative_and_client_controlled():
    cfg = main._build_realtime_input_config(main.types)
    assert cfg is not None
    aad = cfg.automatic_activity_detection
    assert aad.start_of_speech_sensitivity == main.types.StartSensitivity.START_SENSITIVITY_LOW
    assert aad.prefix_padding_ms == 300
    assert cfg.activity_handling == main.types.ActivityHandling.START_OF_ACTIVITY_INTERRUPTS


def test_ui_state_and_controller_map_wake_interrupting_to_listening():
    from pathlib import Path
    from ui.bridge.protocol import UiState

    assert UiState.coerce("WAKE_INTERRUPTING") is UiState.WAKE_INTERRUPTING
    controller_src = Path(__file__).resolve().parent.parent / "ui" / "bridge" / "controller.py"
    assert "'WAKE_INTERRUPTING': 'listening'" in controller_src.read_text(encoding="utf-8")
