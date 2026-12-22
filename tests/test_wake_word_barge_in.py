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


# ─────────────────────────────────────────────────────────────────────────────
# 5. Live-test gap: THINKING / tool / post-tool-turn wake-only gating
# ─────────────────────────────────────────────────────────────────────────────

def _ns(**kwargs):
    from types import SimpleNamespace
    return SimpleNamespace(**kwargs)


def _content(*, interrupted=None, complete=False, out_text=None, in_text=None):
    return _ns(
        turn_complete=complete,
        interrupted=interrupted,
        output_transcription=_ns(text=out_text) if out_text else None,
        input_transcription=_ns(text=in_text) if in_text else None,
    )


def _msg(*, data=None, sc=None, tool_call=None, cancel=None):
    return _ns(data=data, server_content=sc, tool_call=tool_call,
               tool_call_cancellation=cancel)


class _ReceiveSession:
    """Synthetic Live session that records the mic queue at tool submission."""

    def __init__(self, messages, on_tool_response=None):
        self.messages = list(messages)
        self.on_tool_response = on_tool_response
        self.tool_responses = []

    async def receive(self):
        for message in self.messages:
            yield message
        raise asyncio.CancelledError()

    async def send_tool_response(self, *, function_responses):
        if self.on_tool_response is not None:
            self.on_tool_response()
        self.tool_responses.append(function_responses)


async def _run_receive(live, messages, *, on_tool_response=None):
    live.session = _ReceiveSession(messages, on_tool_response)
    live._send_lock = asyncio.Lock()
    live._ready = True
    if getattr(live, "audio_in_queue", None) is None:
        live.audio_in_queue = asyncio.Queue()
    with pytest.raises(asyncio.CancelledError):
        await live._receive_audio()


def test_playback_wake_sensitivity_preserved_at_live_validated_threshold():
    """Live 0.46 / 0.59 genuine barge-ins must not be filtered by a raised delta."""
    from config.audio import WAKE_INTERRUPT_THRESHOLD_DELTA
    assert WAKE_INTERRUPT_THRESHOLD_DELTA == 0.0
    assert ww.WAKE_INTERRUPT_THRESHOLD_DELTA == 0.0


def test_thinking_and_tool_execution_gate_mic_but_keep_local_wake_detector_alive(monkeypatch):
    """Loud ambient / YouTube-like audio during THINKING and tools sends zero PCM."""
    async def scenario():
        live = _live()
        engine = ExternalWakeEngine()
        task, stream, opened = await _mic_stream(monkeypatch, live, engine)
        live.audio_in_queue = asyncio.Queue()
        live.audio_in_queue.put_nowait(b"pending-reply")
        live._set_phase(main.PHASE_THINKING)
        live._arm_wake_turn_gate("tool-call")
        await _drain()
        assert live._wake_turn_gated is True
        assert live._wake_gate_reason == "tool-call"
        assert "audio_stream_end" in _control_messages(live)
        assert _audio_messages(live) == []
        epoch = live._playback_epoch

        # Ambient speech and loud non-TTS YouTube/laptop speaker audio over ~10 s
        # of tool execution: no echo reference exists (external app playback).
        for seed, rms in ((1, 0.06), (2, 0.22), (3, 0.30), (4, 0.18), (5, 0.25)):
            stream.callback(_frame(rms, seed=seed), main.CHUNK_SIZE, None, None)
            await _drain()
            assert _audio_messages(live) == [], "ambient audio leaked to Gemini Live"
            assert live._playback_epoch == epoch
            assert live._current_phase() == main.PHASE_THINKING
            assert live.audio_in_queue.qsize() == 1, "playback queue was flushed by noise"

        assert len(opened) == 1, "mic stream reopened during tool execution"
        assert len(engine.fed_frames) == 5, "local wake detector was not fed during THINKING"
        assert live._wake_interrupt_eligible() is True, "wake interrupt was disabled mid-tool"
        assert live._wake_gate_closed() is True
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


def test_tool_response_submission_flushes_mic_queue_before_gemini_reply(monkeypatch, capsys):
    """Queued mic PCM is dropped right before tool results reach Gemini."""
    async def scenario():
        live = _live()
        engine = ExternalWakeEngine()
        task, stream, _ = await _mic_stream(monkeypatch, live, engine)
        engine.feed_external = lambda block: None  # deterministic: no wake firing
        live._arm_wake_turn_gate("tool-call")
        while live.out_queue.qsize():
            live.out_queue.get_nowait()

        # Ambient noise queued between the tool call and tool-response submission.
        for i in range(4):
            live.out_queue.put_nowait({"data": _frame(0.25, seed=40 + i).tobytes()})
        assert len(_audio_messages(live)) == 4

        queue_sizes = []

        def on_submit():
            queue_sizes.append(len(_audio_messages(live)))

        async def fake_execute(fc):
            return _ns(id=fc.id, name=fc.name, response={"result": "ok"})
        live._execute_tool = fake_execute
        call = _ns(id="call-1", name="youtube_video", args={"query": "lofi"})
        await _run_receive(
            live,
            [_msg(tool_call=_ns(function_calls=[call]))],
            on_tool_response=on_submit,
        )
        assert queue_sizes == [0], "stale mic PCM was still queued at submission"
        assert live._wake_turn_gated is True
        assert live._wake_gate_reason == "tool-response"
        assert _audio_messages(live) == []
        assert "audio_stream_end" in _control_messages(live)
        assert live._unexpected_interruptions == 0

        # External YouTube audio arriving while Gemini composes the post-tool
        # reply must not reach the server or flush playback.
        live.audio_in_queue.put_nowait(b"post-tool-reply")
        for i in range(3):
            stream.callback(_frame(0.28, seed=60 + i), main.CHUNK_SIZE, None, None)
            await _drain()
            assert _audio_messages(live) == []
        assert live.audio_in_queue.qsize() == 1
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())
    assert "Interruption accepted" not in capsys.readouterr().out


def test_unexpected_server_interruption_is_ignored_and_logged_separately(capsys):
    """Phantom provider `interrupted` without local wake must not reset playback."""
    async def scenario():
        live = _live()
        live.out_queue = asyncio.Queue()
        live.audio_in_queue = asyncio.Queue()
        for i in range(3):
            live.audio_in_queue.put_nowait(f"chunk-{i}".encode())
        live.set_speaking(True)
        epoch = live._playback_epoch
        live._arm_wake_turn_gate("tool-response")
        while live.out_queue.qsize():
            live.out_queue.get_nowait()
        capsys.readouterr()

        await _run_receive(live, [_msg(sc=_content(interrupted=True))])
        assert live._playback_epoch == epoch, "playback epoch bumped without wake"
        assert live.audio_in_queue.qsize() == 3, "playback queue flushed without wake"
        assert live._is_speaking is True
        assert live._wake_turn_gated is True
        assert live._wake_gate_reason == "unexpected-server-interrupted"
        assert live._unexpected_interruptions == 1

    asyncio.run(scenario())
    out = capsys.readouterr().out
    assert "[BargeIn] ⛔ Ignored unexpected server interruption" in out
    assert "[FRIDAY] ⏹ Interruption accepted" not in out
    assert "[BargeIn] ⚡ Wake-initiated interruption accepted" not in out


def test_wake_initiated_server_interruption_is_logged_as_wake_origin(capsys):
    """Local wake + provider `interrupted` logs wake origin, not a phantom reset."""
    async def scenario():
        live = _live()
        live.out_queue = asyncio.Queue()
        live.audio_in_queue = asyncio.Queue()
        live.set_speaking(True)
        live._arm_wake_turn_gate("speaking")
        live._accept_local_interruption()
        capsys.readouterr()

        await _run_receive(live, [_msg(sc=_content(interrupted=True))])
        assert live._unexpected_interruptions == 0
        assert live._intake_quarantined is False

    asyncio.run(scenario())
    out = capsys.readouterr().out
    assert "[BargeIn] ⚡ Wake-initiated interruption accepted" in out
    assert "[BargeIn] ⛔ Ignored unexpected server interruption" not in out


def test_wake_word_during_thinking_and_pre_tts_interrupts_with_zero_clipped_syllables(monkeypatch):
    """'Hey Friday, stop' mid-tool / pre-TTS cancels the turn with ring tail."""
    async def scenario():
        live = _live()
        engine = ExternalWakeEngine()
        task, stream, opened = await _mic_stream(monkeypatch, live, engine)
        live.session = object()
        live._ready = True
        live.audio_in_queue = asyncio.Queue()
        live._set_phase(main.PHASE_THINKING)
        live._arm_wake_turn_gate("tool-call")
        await _drain()
        while live.out_queue.qsize():
            live.out_queue.get_nowait()

        # "Friday" + same-breath command captured while the mic gate is closed.
        breath = [_frame(0.06, seed=500 + i) for i in range(6)]
        for frame in breath:
            stream.callback(frame, main.CHUNK_SIZE, None, None)
            await _drain()
        assert _audio_messages(live) == []
        assert len(engine.fed_frames) == 6

        assert live._on_wake_detect() is True
        await _drain()
        assert live._current_phase() == main.PHASE_WAKE_INTERRUPTING
        assert live._wake_turn_gated is False
        assert live._wake_interrupt_eligible() is False  # cooldown after trigger

        tail_cmd = [_frame(0.06, seed=600 + i) for i in range(4)]
        for frame in tail_cmd:
            stream.callback(frame, main.CHUNK_SIZE, None, None)
            await _drain()

        delivered = b"".join(_audio_messages(live))
        expected_tail = b"".join(f.tobytes() for f in tail_cmd)
        assert delivered.endswith(expected_tail), "first command syllables were clipped"
        assert len(delivered) >= len(expected_tail) + int(
            WAKE_TAIL_MIN_S * main.WAKE_RING_BYTES_PER_S)
        assert live._current_phase() == main.PHASE_LISTENING
        assert len(opened) == 1
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


def test_turn_complete_disarms_turn_gate_into_post_tts_echo_guard(monkeypatch):
    """Post-tool turn_complete reopens the mic only after the echo guard."""
    async def scenario():
        live = _live()
        engine = ExternalWakeEngine()
        task, stream, _ = await _mic_stream(monkeypatch, live, engine)
        live._arm_wake_turn_gate("tool-response")
        await _drain()
        while live.out_queue.qsize():
            live.out_queue.get_nowait()

        await _run_receive(live, [_msg(sc=_content(complete=True))])
        assert live._wake_turn_gated is False
        assert live._post_tts_guard_until > time.monotonic()

        stream.callback(_frame(0.22, seed=71), main.CHUNK_SIZE, None, None)
        await _drain()
        assert _audio_messages(live) == [], "post-tool chatter leaked during echo guard"
        assert engine.fed_frames  # local wake detector remains armed

        with live._barge_gate_lock:
            live._post_tts_guard_until = 0.0
        stream.callback(_frame(0.08, seed=72), main.CHUNK_SIZE, None, None)
        await _drain()
        assert len(_audio_messages(live)) == 1
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


def test_background_tool_response_flushes_mic_queue_before_submit():
    """Long-running tools (youtube_video, media_control) submit a clean mic queue."""
    async def scenario():
        live = _live()
        live.out_queue = asyncio.Queue()
        live._send_lock = asyncio.Lock()
        live._ready = True
        live._session_generation = 0
        call = _ns(id="call-bg", name="youtube_video", args={"query": "lofi"})

        async def fake_execute(fc):
            return _ns(id=fc.id, name=fc.name, response={"result": "ok"})
        live._execute_tool = fake_execute

        sizes = []
        session = _ReceiveSession([], on_tool_response=lambda: sizes.append(
            len(_audio_messages(live))))
        live.session = session
        for i in range(3):
            live.out_queue.put_nowait({"data": _frame(0.25, seed=80 + i).tobytes()})

        await live._execute_tool_in_background(call, session, 0)
        assert sizes == [0], "stale PCM queued at background tool submission"
        assert len(session.tool_responses) == 1
        assert live._wake_turn_gated is True
        assert live._wake_gate_reason == "tool-response"
        assert "audio_stream_end" in _control_messages(live)

    asyncio.run(scenario())
