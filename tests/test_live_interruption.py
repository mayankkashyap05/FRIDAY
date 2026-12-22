"""Regression tests for live voice interruption and stale-audio protection.

Reproduces the confirmed Windows defects against the active implementation:

1. The mic callback dropped *every* frame while FRIDAY was speaking, so the
   provider's server-side VAD could never hear a barge-in and responses were
   uninterruptible. The echo-aware gate must still block echo-only input.
2. ``_receive_audio`` ignored ``server_content.interrupted`` (the documented
   "stop playback and empty the queue" signal), so an accepted interruption
   never flushed the playback queue and late audio could resurrect the
   cancelled turn.
3. ``tool_call_cancellation`` was ignored, so a provider-discarded background
   tool call could still execute after the interruption that cancelled it.

Everything is synthetic: no network, no sound device, no desktop actions.
"""
from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace as NS
from unittest.mock import MagicMock

import numpy as np
import pytest

import main


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _live(*, muted: bool = False):
    ui = MagicMock()
    ui.muted = muted
    ui.silent_mode = False
    ui._dispatch.side_effect = lambda fn, *args, **kwargs: fn(*args, **kwargs)
    live = main.FridayLive(ui)
    live._loop = live._send_lock = object()
    # These tests exercise provider-driven `interrupted` and the legacy
    # echo-gated barge-in contract; wake_word-mode server interruptions are
    # intentionally ignored and are covered in test_wake_word_barge_in.py.
    live._barge_in_mode = "open_mic"
    return live


def _frame(rms: float) -> np.ndarray:
    """Constant-sign int16 frame whose normalised RMS equals ``rms``."""
    value = int(round(rms * 32768))
    return np.full(main.CHUNK_SIZE, value, dtype=np.int16)


def _content(*, interrupted=None, complete=False, out_text=None, in_text=None,
             omit_interrupted: bool = False):
    fields = dict(
        turn_complete=complete,
        output_transcription=NS(text=out_text) if out_text else None,
        input_transcription=NS(text=in_text) if in_text else None,
    )
    if not omit_interrupted:
        fields["interrupted"] = interrupted
    return NS(**fields)


def _msg(*, data=None, sc=None, tool_call=None, cancel=None):
    return NS(data=data, server_content=sc, tool_call=tool_call,
              tool_call_cancellation=cancel)


class _Session:
    """Synthetic Live session: yields messages, then ends like a cancelled one."""

    def __init__(self, messages, between=None):
        self.messages = list(messages)
        self.between = between
        self.sent = []

    async def receive(self):
        for index, message in enumerate(self.messages):
            if self.between is not None:
                self.between(index)
            yield message
        raise asyncio.CancelledError()

    async def send_tool_response(self, function_responses):
        self.sent.append(function_responses)


async def _run_receive(live, messages, *, between=None):
    live.session = _Session(messages, between=between)
    live._send_lock = asyncio.Lock()
    live._ready = True
    with pytest.raises(asyncio.CancelledError):
        await live._receive_audio()


class _InputStream:
    def __init__(self, **kwargs):
        self.callback = kwargs["callback"]

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


async def _mic_stream(monkeypatch, live, *, mode: str = "wake_word"):
    captured = []

    class FakeSD:
        @staticmethod
        def InputStream(**kwargs):
            stream = _InputStream(**kwargs)
            captured.append(stream)
            return stream

    monkeypatch.setattr(main, "sd", FakeSD)
    monkeypatch.setattr(main, "_wake_recording_active", lambda: False)
    live._barge_in_mode = mode
    live.out_queue = asyncio.Queue(maxsize=64)
    task = asyncio.create_task(live._listen_audio())
    for _ in range(500):
        if captured:
            break
        await asyncio.sleep(0.001)
    assert captured, "mic stream never opened"
    return task, captured[0]


def _controls(live) -> list[str]:
    """Pop any queued Live API control messages (e.g. audio_stream_end)."""
    found = []
    pending = []
    while True:
        try:
            msg = live.out_queue.get_nowait()
        except asyncio.QueueEmpty:
            break
        if "control" in msg:
            found.append(msg["control"])
        else:
            pending.append(msg)
    for msg in pending:
        live.out_queue.put_nowait(msg)
    return found


def _queued_audio(live) -> list[bytes]:
    return [msg["data"] for msg in list(live.out_queue._queue) if "data" in msg]


async def _drain(loop_count: int = 3):
    for _ in range(loop_count):
        await asyncio.sleep(0)


# ─────────────────────────────────────────────────────────────────────────────
# Group A — voice activity and input gating
# ─────────────────────────────────────────────────────────────────────────────

def test_barge_gate_early_response_accepts_loud_speech_and_blocks_echo_noise():
    """Early response must not suppress loud barge-in, while blocking echo/noise."""
    live = _live()
    live.set_speaking(True)
    assert live._barge_in_passes(_frame(0.05)) is False   # acoustic echo
    assert live._barge_in_passes(_frame(0.01)) is False   # room noise
    assert live._barge_in_passes(_frame(0.30)) is True    # loud early speech passes immediately


def test_barge_gate_blocks_echo_reference_and_forwards_genuine_speech():
    """Echo-only input must not open the gate; speech above it must."""
    live = _live()
    live.set_speaking(True)
    live._speech_started_at = time.monotonic() - (main.BARGE_IN_ADAPT_S + 1.0)
    live._echo_ref = 0.05                         # learned echo level

    echo = _frame(0.05)
    for _ in range(5):
        assert live._barge_in_passes(echo) is False       # echo stays blocked

    speech = _frame(0.15)
    assert live._barge_in_passes(speech) is True          # user talks over it


def test_barge_gate_echo_sequence_then_genuine_speech():
    """Group A scenario: echo-only frames, then genuine speech is forwarded."""
    live = _live()
    live.set_speaking(True)
    live._speech_started_at = time.monotonic() - (main.BARGE_IN_ADAPT_S + 1.0)
    live._echo_ref = 0.05
    decisions = [live._barge_in_passes(_frame(level))
                 for level in (0.05, 0.05, 0.12, 0.05, 0.18)]
    assert decisions == [False, False, True, False, True]


def test_barge_gate_adapt_window_learns_the_echo_reference():
    """Sub-threshold frames raise the reference toward the echo level."""
    live = _live()
    live.set_speaking(True)                       # window open
    for _ in range(12):
        live._barge_in_passes(_frame(0.05))
    assert live._echo_ref == pytest.approx(0.05, abs=0.015)


def test_barge_gate_malformed_frames_never_forward():
    """Zero-length / garbage frames must not slip through (NaN < floor
    evaluates False, which would otherwise fall through to True)."""
    live = _live()
    live.set_speaking(True)
    assert live._barge_in_passes(np.zeros(0, dtype=np.int16)) is False
    assert live._barge_in_passes(None) is False

    class _Boom:
        size = 4

        def astype(self, *_a, **_k):
            raise RuntimeError("driver returned garbage")

    assert live._barge_in_passes(_Boom()) is False
    # Float frames carrying NaN must fail the isfinite guard, not compare
    # False against the floor and forward.
    assert live._barge_in_passes(np.full(8, np.nan, dtype=np.float32)) is False


def test_new_response_restart_echo_learning_but_bursts_do_not():
    """Only a False→True speaking transition restarts the adapt window."""
    live = _live()
    live.set_speaking(True)
    live._speech_started_at = time.monotonic() - 10.0
    live._echo_ref = 0.09                         # learned from last reply

    live.set_speaking(True)                       # transcription burst: no reset
    assert live._echo_ref == pytest.approx(0.09)
    assert time.monotonic() - live._speech_started_at > 9.0

    live.set_speaking(False)
    live.set_speaking(True)                       # fresh response: full reset
    assert live._echo_ref == 0.0
    assert time.monotonic() - live._speech_started_at < main.BARGE_IN_ADAPT_S


def test_idle_mic_frames_still_forward(monkeypatch):
    """While idle the gate must not change existing mic behaviour."""
    async def scenario():
        live = _live()
        task, stream = await _mic_stream(monkeypatch, live)
        stream.callback(_frame(0.02), main.CHUNK_SIZE, None, None)
        await _drain()
        assert live.out_queue.qsize() == 1
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(scenario())


def test_playback_forwards_speech_and_blocks_echo_at_callback_level(monkeypatch):
    """End-to-end callback: echo dropped, speech delivered during playback (open_mic)."""
    async def scenario():
        live = _live()
        task, stream = await _mic_stream(monkeypatch, live, mode="open_mic")
        live.set_speaking(True)
        assert _controls(live) == []
        live._speech_started_at = time.monotonic() - (main.BARGE_IN_ADAPT_S + 1.0)
        live._echo_ref = 0.05

        stream.callback(_frame(0.05), main.CHUNK_SIZE, None, None)   # echo
        await _drain()
        assert live.out_queue.qsize() == 0

        stream.callback(_frame(0.15), main.CHUNK_SIZE, None, None)   # speech
        await _drain()
        assert live.out_queue.qsize() == 1
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(scenario())


@pytest.mark.parametrize("suppression", ["muted", "standby", "recording"])
def test_privacy_and_standby_suppressions_still_win(monkeypatch, suppression):
    """Mute, wake-word standby and wake-recording keep the mic path closed."""
    async def scenario():
        live = _live()
        task, stream = await _mic_stream(monkeypatch, live)
        if suppression == "muted":
            live.ui.muted = True
        elif suppression == "standby":
            live._wake_mode_active = True
            live._awake = False
        else:
            monkeypatch.setattr(main, "_wake_recording_active", lambda: True)

        stream.callback(_frame(0.30), main.CHUNK_SIZE, None, None)
        await _drain()
        assert live.out_queue.qsize() == 0
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(scenario())


# ─────────────────────────────────────────────────────────────────────────────
# Group B — provider interruption events
# ─────────────────────────────────────────────────────────────────────────────

def test_interrupted_flushes_queue_and_releases_speaking():
    async def scenario():
        live = _live()
        live.audio_in_queue = asyncio.Queue()
        for _ in range(3):
            live.audio_in_queue.put_nowait(b"old")
        live.set_speaking(True)
        epoch_before = live._playback_epoch

        await _run_receive(live, [
            _msg(sc=_content(interrupted=True)),   # accepted interruption
            _msg(data=b"late"),                    # stale, same turn
            _msg(sc=_content(complete=True)),      # interrupted>turn_complete
            _msg(data=b"fresh"),                   # next valid response
        ])

        assert live.audio_in_queue.qsize() == 1
        assert live.audio_in_queue.get_nowait() == b"fresh"
        assert live._is_speaking is False
        assert live._playback_epoch == epoch_before + 1
        assert live._turn_complete is False
        assert live._intake_quarantined is False

    asyncio.run(scenario())


def test_interrupted_message_carrying_audio_keeps_nothing():
    async def scenario():
        live = _live()
        live.audio_in_queue = asyncio.Queue()
        live.audio_in_queue.put_nowait(b"queued")
        live.set_speaking(True)

        await _run_receive(live, [
            _msg(data=b"same-message", sc=_content(interrupted=True)),
        ])

        assert live.audio_in_queue.qsize() == 0
        assert live._is_speaking is False

    asyncio.run(scenario())


def test_audio_during_quarantine_is_discarded_until_turn_complete():
    async def scenario():
        live = _live()
        live.audio_in_queue = asyncio.Queue()
        live.set_speaking(True)

        await _run_receive(live, [
            _msg(sc=_content(interrupted=True)),
            _msg(data=b"stale-1"),
            _msg(data=b"stale-2"),
            _msg(sc=_content(complete=True)),
            _msg(data=b"fresh"),
        ])

        assert live.audio_in_queue.qsize() == 1
        assert live.audio_in_queue.get_nowait() == b"fresh"
        assert live._intake_quarantined is False
        assert live._interrupted_turn_pending is False

    asyncio.run(scenario())


def test_interrupted_turn_completion_does_not_set_playback_flag():
    """The cancelled turn's turn_complete must not arm a playback release."""
    async def scenario():
        live = _live()
        live.audio_in_queue = asyncio.Queue()
        live.set_speaking(True)

        await _run_receive(live, [
            _msg(sc=_content(interrupted=True)),
            _msg(sc=_content(complete=True)),
        ])

        assert live._turn_complete is False
        assert live._intake_quarantined is False
        assert live._interrupted_turn_pending is False
        assert live._is_speaking is False

    asyncio.run(scenario())


def test_output_transcription_after_interrupted_cannot_reclose_the_mic():
    async def scenario():
        live = _live()
        live.audio_in_queue = asyncio.Queue()
        live.set_speaking(True)

        await _run_receive(live, [
            _msg(sc=_content(interrupted=True)),
            _msg(sc=_content(out_text="cut off mid")),   # ordering not guaranteed
        ])

        assert live._is_speaking is False, (
            "a late transcript re-raised the speaking flag and re-closed the "
            "mic gate the interruption just reopened")

    asyncio.run(scenario())


def test_duplicate_interrupted_events_are_idempotent():
    async def scenario():
        live = _live()
        live.audio_in_queue = asyncio.Queue()
        for _ in range(4):
            live.audio_in_queue.put_nowait(b"old")
        live.set_speaking(True)

        await _run_receive(live, [
            _msg(sc=_content(interrupted=True)),
            _msg(sc=_content(interrupted=True)),
            _msg(sc=_content(interrupted=True)),
        ])

        assert live.audio_in_queue.qsize() == 0
        assert live._is_speaking is False
        assert live._pending_background_tools == {}

    asyncio.run(scenario())


def test_missing_optional_server_fields_are_tolerated():
    """A message without the `interrupted` field must behave as before."""
    async def scenario():
        live = _live()
        live.audio_in_queue = asyncio.Queue()

        await _run_receive(live, [
            _msg(data=b"a", sc=_content(omit_interrupted=True)),
            _msg(data=b"b", sc=_content(complete=True, omit_interrupted=True)),
        ])

        assert live.audio_in_queue.qsize() == 2
        assert live._turn_complete is True

    asyncio.run(scenario())


def test_quarantine_guard_expiry_recovers_intake_without_turn_complete():
    """A missing provider turn_complete must not mute later responses."""
    async def scenario():
        live = _live()
        live.audio_in_queue = asyncio.Queue()
        live.set_speaking(True)

        def rewind(index):
            if index == 1:
                live._interruption_at = (
                    time.monotonic() - main.INTERRUPT_STALE_AUDIO_GUARD_S - 1.0
                )

        await _run_receive(live, [
            _msg(sc=_content(interrupted=True)),
            _msg(data=b"after-guard"),
            _msg(sc=_content(complete=True)),   # late ordinary completion
        ], between=rewind)

        assert live.audio_in_queue.qsize() == 1
        assert live.audio_in_queue.get_nowait() == b"after-guard"
        assert live._intake_quarantined is False
        assert live._turn_complete is True      # treated as an ordinary end

    asyncio.run(scenario())


def test_interrupted_then_fresh_response_plays_end_to_end():
    """Full recovery: interruption, cancelled turn completion, new response."""
    async def scenario():
        live = _live()
        live.audio_in_queue = asyncio.Queue()
        for _ in range(6):
            live.audio_in_queue.put_nowait(b"old")
        live.set_speaking(True)

        await _run_receive(live, [
            _msg(sc=_content(interrupted=True)),
            _msg(data=b"stale"),
            _msg(sc=_content(complete=True)),
            _msg(sc=_content(out_text="new answer")),
            _msg(data=b"fresh-1"),
            _msg(data=b"fresh-2"),
        ])

        chunks = []
        while not live.audio_in_queue.empty():
            chunks.append(live.audio_in_queue.get_nowait())
        assert chunks == [b"fresh-1", b"fresh-2"]
        assert live._is_speaking is True        # new response is live again

    asyncio.run(scenario())


def test_receive_loop_resets_quarantine_for_a_replacement_session():
    async def scenario():
        live = _live()
        live._intake_quarantined = True          # leftover from old session
        live._interrupted_turn_pending = True
        live.audio_in_queue = asyncio.Queue()

        await _run_receive(live, [_msg(data=b"new-session-audio")])

        assert live.audio_in_queue.qsize() == 1  # successor session is not muted

    asyncio.run(scenario())


# ─────────────────────────────────────────────────────────────────────────────
# Group C — playback and stale-audio handling
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("queued", [0, 1, 25])
def test_interruption_flushes_empty_single_and_many_queued_chunks(queued, capsys):
    live = _live()
    live.audio_in_queue = asyncio.Queue()
    for _ in range(queued):
        live.audio_in_queue.put_nowait(b"x" * 1024)
    live.set_speaking(True)

    live._accept_interruption()

    assert live.audio_in_queue.qsize() == 0
    assert live._is_speaking is False
    if queued:
        assert f"dropped {queued} queued audio chunk(s)" in capsys.readouterr().out


def test_interruption_with_empty_queue_is_harmless_and_repeatedly_safe():
    live = _live()
    live.audio_in_queue = asyncio.Queue()
    epoch = live._playback_epoch
    for _ in range(20):
        live._accept_interruption()
    assert live._playback_epoch == epoch + 20
    assert live.audio_in_queue.qsize() == 0
    assert live._is_speaking is False


def test_accept_interruption_is_safe_after_session_teardown():
    """Shutdown path: queues are already None when teardown runs."""
    live = _live()
    live.audio_in_queue = None
    live.set_speaking(True)
    live._accept_interruption()                  # must not raise
    assert live._is_speaking is False


def test_flush_audio_and_interruption_both_idempotent():
    live = _live()
    live.audio_in_queue = asyncio.Queue()
    for _ in range(3):
        live.audio_in_queue.put_nowait(b"x")
    live.flush_audio()                           # UI text-only path
    live._accept_interruption()                  # provider path
    live.flush_audio()
    assert live.audio_in_queue.qsize() == 0


def test_interruption_during_blocking_write_cannot_restart_playback(monkeypatch):
    """A chunk already dequeued by the player completes once; queued siblings
    are flushed; the next valid response plays normally afterwards."""
    writes = []
    started = threading.Event()
    release = threading.Event()
    closed = []

    class Stream:
        def __init__(self, **_kwargs):
            pass

        def start(self):
            pass

        def write(self, chunk):
            started.set()
            release.wait(timeout=5)
            writes.append(chunk)

        def stop(self):
            pass

        def close(self):
            closed.append(True)

    monkeypatch.setattr(main, "sd", NS(RawOutputStream=Stream))

    async def scenario():
        live = _live()
        live.audio_in_queue = asyncio.Queue()
        for chunk in (b"A", b"B", b"C"):
            live.audio_in_queue.put_nowait(chunk)
        live.set_speaking(True)
        task = asyncio.create_task(live._play_audio())

        assert await asyncio.to_thread(started.wait, 5), "player never wrote"
        live._accept_interruption()              # flush B and C, bump epoch
        release.set()
        await asyncio.sleep(0.05)

        live.audio_in_queue.put_nowait(b"FRESH")  # next valid response
        for _ in range(100):
            if b"FRESH" in writes:
                break
            await asyncio.sleep(0.005)

        assert live._is_speaking is True          # re-armed by the fresh chunk
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        return True

    assert asyncio.run(scenario())
    assert writes == [b"A", b"FRESH"], writes    # B, C never reached the device
    assert closed == [True]                      # stream still cleaned up


def test_repeated_interruption_recovery_cycles_do_not_accumulate_state():
    live = _live()
    live.audio_in_queue = asyncio.Queue()
    live.set_speaking(True)
    bg_before = len(live._background_tasks)
    pending_before = len(live._pending_background_tools)

    for cycle in range(20):
        for _ in range(5):
            live.audio_in_queue.put_nowait(bytes([cycle]))
        live._accept_interruption()
        assert live.audio_in_queue.qsize() == 0
        live.audio_in_queue.put_nowait(b"fresh")
        assert live.audio_in_queue.qsize() == 1
        live.audio_in_queue.get_nowait()
        live.set_speaking(True)

    assert len(live._background_tasks) == bg_before
    assert len(live._pending_background_tools) == pending_before
    assert live._is_speaking is True


def test_interruption_state_processing_is_prompt():
    """Phase K: 50 accept cycles (flush + flags) under a generous bound.

    Structural guarantee: ``_accept_interruption`` is fully synchronous, so
    internal processing cannot wait on I/O; the bound only guards against
    accidental future complexity, not hardware timing.
    """
    live = _live()
    live.audio_in_queue = asyncio.Queue()
    live.set_speaking(True)
    start = time.monotonic()
    for _ in range(50):
        for _ in range(5):
            live.audio_in_queue.put_nowait(b"x" * 1024)
        live._accept_interruption()
    elapsed = time.monotonic() - start
    assert elapsed < 1.0, f"50 interruption cycles took {elapsed:.3f}s"
    assert live.audio_in_queue.qsize() == 0


# ─────────────────────────────────────────────────────────────────────────────
# Group D — concurrency and shutdown
# ─────────────────────────────────────────────────────────────────────────────

def test_interrupted_while_receive_loop_is_active_is_processed_inline():
    """The interruption itself arrives through the receive loop (Group B
    covers semantics); here the loop keeps draining afterwards."""
    async def scenario():
        live = _live()
        live.audio_in_queue = asyncio.Queue()
        await _run_receive(live, [
            _msg(sc=_content(interrupted=True)),
            _msg(data=b"1"),
            _msg(data=b"2"),
            _msg(sc=_content(complete=True)),
            _msg(data=b"3"),
        ])
        assert live.audio_in_queue.qsize() == 1

    asyncio.run(scenario())


def test_muted_ui_interruption_still_publishes_release():
    """UI responsiveness: interruption with a muted UI must not raise."""
    live = _live(muted=True)
    live.audio_in_queue = asyncio.Queue()
    live.audio_in_queue.put_nowait(b"x")
    live.set_speaking(True)
    live._accept_interruption()
    assert live._is_speaking is False
    assert live.audio_in_queue.qsize() == 0


# ─────────────────────────────────────────────────────────────────────────────
# Group G — tool cancellation and security preservation
# ─────────────────────────────────────────────────────────────────────────────

def test_provider_cancellation_before_background_start_never_executes():
    """A cancelled call that had not started must not run its side effect."""
    live = _live()
    executed = []
    live._tool_handlers["wake_word"] = (
        lambda _args: executed.append(1) or "ok", 10)
    fc = NS(name="wake_word", args={"action": "setup"}, id="call-cancel-1")

    async def scenario():
        await _run_receive(live, [
            _msg(tool_call=NS(function_calls=[fc])),
            _msg(cancel=NS(ids=["call-cancel-1"])),
        ])
        await asyncio.sleep(0.05)
        await asyncio.gather(*tuple(live._background_tasks),
                             return_exceptions=True)

    asyncio.run(scenario())
    assert executed == [], "cancelled tool executed anyway"
    assert "call-cancel-1" in live._seen_tool_call_ids
    assert live._pending_background_tools == {}


def test_provider_cancellation_of_running_tool_drops_result_without_replay():
    """A running side effect finishes exactly once; its result is never sent
    into the discarded turn and never replayed."""
    live = _live()
    executed = []
    handler_started = threading.Event()
    handler_release = threading.Event()
    handler_done = threading.Event()

    def handler(_args):
        executed.append(1)
        handler_started.set()
        handler_release.wait(timeout=5)
        handler_done.set()
        return "done"

    live._tool_handlers["wake_word"] = (handler, 10)
    fc = NS(name="wake_word", args={"action": "setup"}, id="call-run-1")

    class SlowSession(_Session):
        async def receive(self):
            yield _msg(tool_call=NS(function_calls=[fc]))
            assert await asyncio.to_thread(handler_started.wait, 5)
            yield _msg(cancel=NS(ids=["call-run-1"]))
            raise asyncio.CancelledError()

    async def scenario():
        live.session = SlowSession([])
        live._send_lock = asyncio.Lock()
        live._ready = True
        with pytest.raises(asyncio.CancelledError):
            await live._receive_audio()
        handler_release.set()
        assert await asyncio.to_thread(handler_done.wait, 5)
        await asyncio.sleep(0.05)
        await asyncio.gather(*tuple(live._background_tasks),
                             return_exceptions=True)

    asyncio.run(scenario())
    assert executed == [1], "side effect must run at most once"
    assert live.session.sent == [], "result of a cancelled call was sent"
    assert live._pending_background_tools == {}


def test_cancelled_tool_id_redelivery_is_suppressed():
    """Re-delivery of a cancelled ID must never dispatch again."""
    live = _live()
    executed = []
    live._tool_handlers["wake_word"] = (
        lambda _args: executed.append(1) or "ok", 10)
    fc = NS(name="wake_word", args={"action": "setup"}, id="call-dup-1")

    async def scenario():
        await _run_receive(live, [
            _msg(tool_call=NS(function_calls=[fc])),
            _msg(cancel=NS(ids=["call-dup-1"])),
            _msg(tool_call=NS(function_calls=[fc])),   # redelivery
        ])
        await asyncio.sleep(0.05)
        await asyncio.gather(*tuple(live._background_tasks),
                             return_exceptions=True)

    asyncio.run(scenario())
    assert executed == []


def test_completed_background_tool_is_not_rerun_by_later_cancellation():
    live = _live()
    executed = []
    live._tool_handlers["wake_word"] = (
        lambda _args: executed.append(1) or "ok", 10)
    fc = NS(name="wake_word", args={"action": "setup"}, id="call-done-1")

    class DoneFirst(_Session):
        async def receive(self):
            yield _msg(tool_call=NS(function_calls=[fc]))
            await asyncio.sleep(0.1)               # let the task finish
            yield _msg(cancel=NS(ids=["call-done-1"]))
            raise asyncio.CancelledError()

    async def scenario():
        live.session = DoneFirst([])
        live._send_lock = asyncio.Lock()
        live._ready = True
        with pytest.raises(asyncio.CancelledError):
            await live._receive_audio()
        await asyncio.sleep(0.05)
        await asyncio.gather(*tuple(live._background_tasks),
                             return_exceptions=True)
        return live.session.sent

    sent = asyncio.run(scenario())
    assert executed == [1], "completed tool must not run twice"
    assert len(sent) == 1, "its single result was sent exactly once"


def test_cancellation_of_unknown_or_inline_ids_is_a_noop():
    live = _live()
    live._cancel_background_tool_calls(None)      # None tolerated
    live._cancel_background_tool_calls([])        # empty tolerated
    live._cancel_background_tool_calls(["never-seen", "", None, 7])
    assert live._pending_background_tools == {}


def test_interrupted_turn_does_not_touch_one_shot_confirmation_state():
    """Interruption must not clear or consume the one-shot approval token."""
    live = _live()
    live._pending_card_token = "tok-1"
    live._human_confirmed = True
    live._approved_card_token = "tok-1"
    live._accept_interruption()
    assert live._has_human_confirmation("tok-1") is True
    assert live._consume_human_confirmation(True, "tok-1") is True
    assert live._consume_human_confirmation(True, "tok-1") is False


# ─────────────────────────────────────────────────────────────────────────────
# Group H — playback-reference echo suppression, sliced abort, pre-roll & races
# ─────────────────────────────────────────────────────────────────────────────

def _synth_voice(n_samples: int, sr: int, seed: int = 7, f0: float = 170.0,
                 rms_target: float = 0.12) -> np.ndarray:
    rng = np.random.default_rng(seed)
    t = np.arange(n_samples, dtype=np.float64) / sr
    f0_t = f0 * (1.0 + 0.08 * np.sin(2.0 * np.pi * 1.6 * t))
    phase = 2.0 * np.pi * np.cumsum(f0_t) / sr
    sig = (
        0.55 * np.sin(phase)
        + 0.30 * np.sin(2.0 * phase + 0.4)
        + 0.20 * np.sin(3.0 * phase + 1.1)
        + rng.normal(0.0, 0.08, size=n_samples)
    )
    syll = 0.55 + 0.45 * np.sin(2.0 * np.pi * 3.8 * t)
    out = sig * np.clip(syll, 0.08, 1.0)
    cur = float(np.sqrt(np.mean(out * out))) or 1.0
    return np.clip(out * (rms_target / cur), -0.98, 0.98)


def _echo_from_24k(spk_24k: np.ndarray, delay_ms: float, gain,
                   reverb: bool = True, clip_level: float | None = None,
                   highpass: bool = False) -> np.ndarray:
    kernel = np.hanning(7)
    kernel /= kernel.sum()
    filtered = np.convolve(spk_24k, kernel, mode="same")
    n16 = int(round(len(spk_24k) * 16000 / 24000))
    spk_16k = np.interp(np.linspace(0, len(filtered) - 1, n16), np.arange(len(filtered)), filtered)
    if highpass:
        hp = np.zeros_like(spk_16k)
        for i in range(1, len(spk_16k)):
            hp[i] = 0.89 * (hp[i - 1] + spk_16k[i] - spk_16k[i - 1])
        spk_16k = hp
    d = int(round(delay_ms * 16000 / 1000.0))
    out = np.zeros_like(spk_16k)
    if d < len(spk_16k):
        out[d:] += spk_16k[:len(spk_16k) - d]
    if reverb:
        for tap_ms, tap_g in ((18.0, 0.35), (42.0, 0.18), (75.0, 0.08)):
            td = d + int(round(tap_ms * 16000 / 1000.0))
            if td < len(spk_16k):
                out[td:] += tap_g * spk_16k[:len(spk_16k) - td]
    out = out * gain
    if clip_level is not None:
        out = np.clip(out, -clip_level, clip_level)
    return out


def _to_i16(x: np.ndarray) -> np.ndarray:
    return np.clip(np.round(x * 32767.0), -32768, 32767).astype(np.int16)


def _run_echo_guard_trace(live, spk_24k: np.ndarray, mic_16k: np.ndarray,
                          spk_start_frame: int = 0) -> list[bool]:
    decisions = []
    n_frames = len(mic_16k) // main.CHUNK_SIZE
    live.set_speaking(True)
    for idx in range(n_frames):
        if idx >= spk_start_frame:
            s0 = int(round((idx - spk_start_frame) * main.CHUNK_SIZE * 24000 / 16000))
            s1 = int(round((idx - spk_start_frame + 1) * main.CHUNK_SIZE * 24000 / 16000))
            if s1 <= len(spk_24k):
                live._echo_guard.push_render_pcm(_to_i16(spk_24k[s0:s1]).tobytes())
        decisions.append(bool(live._barge_in_passes(
            _to_i16(mic_16k[idx * main.CHUNK_SIZE:(idx + 1) * main.CHUNK_SIZE])
        )))
    return decisions


@pytest.mark.parametrize("delay_ms", [85.0, 520.0])
def test_echo_guard_blocks_dynamic_reverberant_echo_and_gain_jumps(delay_ms):
    """Dynamic TTS echo (delayed, reverberant, and stepping 0.15 -> 0.80) stays blocked."""
    dur = 3.0
    spk = _synth_voice(int(dur * 24000), 24000, seed=11, f0=195.0, rms_target=0.14)
    n16 = int(dur * 16000)
    gain = np.where(np.arange(n16) < int(1.4 * 16000), 0.15, 0.80)
    amb = np.random.default_rng(12).normal(0.0, 0.004, n16)
    mic = _echo_from_24k(spk, delay_ms=delay_ms, gain=gain, reverb=True) + amb
    decisions = _run_echo_guard_trace(_live(), spk, mic)
    assert sum(decisions) == 0


def test_echo_guard_blocks_clipped_and_highpassed_echo():
    """Speaker clipping and 300 Hz laptop high-pass rolloff remain rejected."""
    dur = 3.0
    spk = _synth_voice(int(dur * 24000), 24000, seed=19, f0=190.0, rms_target=0.28)
    amb = np.random.default_rng(20).normal(0.0, 0.004, int(dur * 16000))
    mic = _echo_from_24k(spk, delay_ms=90.0, gain=0.55, reverb=True,
                         clip_level=0.35, highpass=True) + amb
    decisions = _run_echo_guard_trace(_live(), spk, mic)
    assert sum(decisions) == 0


def test_echo_guard_accepts_early_quiet_and_double_talk_speech():
    """Early barge-in, quiet speech, and double-talk pass while echo outside stays blocked."""
    dur = 3.0
    n16 = int(dur * 16000)
    rng = np.random.default_rng(33)
    amb = rng.normal(0.0, 0.003, n16)

    # 1) Early interruption (0.15s .. 0.65s) over active echo
    spk1 = _synth_voice(int(dur * 24000), 24000, seed=31, f0=195.0, rms_target=0.14)
    usr1 = np.zeros(n16)
    usr1[int(0.15 * 16000):int(0.65 * 16000)] = _synth_voice(
        int(0.50 * 16000), 16000, seed=32, f0=120.0, rms_target=0.06
    )
    d_early = _run_echo_guard_trace(_live(), spk1, _echo_from_24k(spk1, 90.0, 0.30) + usr1 + amb)
    early_tp = sum(d_early[i] for i in range(int(0.15 / 0.064) + 1, int(0.65 / 0.064)))
    early_outside_fp = sum(d_early[i] for i in range(int(0.95 / 0.064), len(d_early)))
    assert early_tp >= 4
    assert early_outside_fp == 0

    # 2) Quiet speech (0.018 RMS) over mild headphone echo
    spk2 = _synth_voice(int(dur * 24000), 24000, seed=34, f0=195.0, rms_target=0.04)
    usr2 = np.zeros(n16)
    usr2[int(1.0 * 16000):int(2.2 * 16000)] = _synth_voice(
        int(1.2 * 16000), 16000, seed=35, f0=125.0, rms_target=0.018
    )
    d_quiet = _run_echo_guard_trace(_live(), spk2, _echo_from_24k(spk2, 50.0, 0.05, reverb=False) + usr2 + amb * 0.5)
    quiet_tp = sum(d_quiet[i] for i in range(int(1.0 / 0.064) + 1, int(2.2 / 0.064)))
    assert quiet_tp >= 10

    # 3) Double-talk (0.055 user over ~0.045 echo)
    spk3 = _synth_voice(int(dur * 24000), 24000, seed=36, f0=195.0, rms_target=0.12)
    usr3 = np.zeros(n16)
    usr3[int(1.0 * 16000):int(2.2 * 16000)] = _synth_voice(
        int(1.2 * 16000), 16000, seed=37, f0=118.0, rms_target=0.055
    )
    d_dt = _run_echo_guard_trace(_live(), spk3, _echo_from_24k(spk3, 95.0, 0.38) + usr3 + amb)
    dt_tp = sum(d_dt[i] for i in range(int(1.0 / 0.064) + 1, int(2.2 / 0.064)))
    assert dt_tp >= 12


def test_echo_guard_handles_early_set_speaking_and_rejects_clicks():
    """output_transcription arriving 500ms before audio and impulsive clicks stay blocked."""
    dur = 3.0
    spk = _synth_voice(int(dur * 24000), 24000, seed=41, f0=195.0, rms_target=0.14)
    n16 = int(dur * 16000)
    amb = np.random.default_rng(42).normal(0.0, 0.004, n16)

    # Late audio after early set_speaking
    delay_frames = int(0.5 / 0.064)
    mic_late = np.zeros(n16)
    s_off = delay_frames * main.CHUNK_SIZE
    tail = _echo_from_24k(spk, 80.0, 0.45)
    mic_late[s_off:] = tail[:n16 - s_off]
    mic_late += amb
    assert sum(_run_echo_guard_trace(_live(), spk, mic_late, spk_start_frame=delay_frames)) == 0

    # Single impulsive click frame
    mic_click = amb.copy()
    mic_click[15 * main.CHUNK_SIZE + 100:15 * main.CHUNK_SIZE + 220] = 0.15
    assert sum(_run_echo_guard_trace(_live(), np.zeros(int(dur * 24000)), mic_click)) == 0


def test_listen_audio_callback_flushes_preroll_on_confirmed_barge_in(monkeypatch):
    """Confirmed moderate speech flushes pre-roll onset frames ahead of current frame."""
    async def scenario():
        live = _live()
        task, stream = await _mic_stream(monkeypatch, live, mode="open_mic")
        live.set_speaking(True)
        assert _controls(live) == []
        # Prime active silent playback reference so _EchoGuard handles evaluation
        live._echo_guard.push_render_pcm(b"\x00" * main.PLAYBACK_SLICE_BYTES)

        # Frame 1: quiet/moderate speech onset (0.03 RMS < immediate 0.08) -> held in pre-roll
        f1 = _to_i16(_synth_voice(main.CHUNK_SIZE, 16000, seed=51, rms_target=0.03))
        stream.callback(f1, main.CHUNK_SIZE, None, None)
        await _drain()
        assert live.out_queue.qsize() == 0

        # Frame 2: second consecutive speech frame confirms -> pre-roll + f2 both queued
        f2 = _to_i16(_synth_voice(main.CHUNK_SIZE, 16000, seed=52, rms_target=0.03))
        stream.callback(f2, main.CHUNK_SIZE, None, None)
        await _drain()
        assert live.out_queue.qsize() == 2
        assert live.out_queue.get_nowait()["data"] == f1.tobytes()
        assert live.out_queue.get_nowait()["data"] == f2.tobytes()

        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(scenario())


def test_play_audio_slices_large_chunk_and_aborts_immediately_on_interruption(monkeypatch):
    """A 1.0s chunk is sliced into 40ms writes and aborted on interruption without draining."""
    chunk_1s = (np.ones(24000, dtype=np.int16) * 1000).tobytes()
    writes = []
    aborts = []
    starts = []
    started_first = threading.Event()
    release_first = threading.Event()

    class Stream:
        def __init__(self, **_kw):
            pass

        def start(self):
            starts.append(True)

        def write(self, data):
            writes.append(data)
            started_first.set()
            if len(writes) == 1:
                release_first.wait(timeout=5.0)

        def abort(self):
            aborts.append(True)

        def stop(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(main, "sd", NS(RawOutputStream=Stream))

    async def scenario():
        live = _live()
        live.audio_in_queue = asyncio.Queue()
        live.audio_in_queue.put_nowait(chunk_1s)
        live.audio_in_queue.put_nowait(chunk_1s)
        task = asyncio.create_task(live._play_audio())

        assert await asyncio.to_thread(started_first.wait, 5.0)
        live._accept_interruption()
        release_first.set()
        await asyncio.sleep(0.05)

        # Next valid turn re-starts stream and plays cleanly
        live.audio_in_queue.put_nowait(b"FRESH")
        for _ in range(100):
            if b"FRESH" in writes:
                break
            await asyncio.sleep(0.005)

        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(scenario())
    assert len(writes[0]) == main.PLAYBACK_SLICE_BYTES
    assert writes == [chunk_1s[:main.PLAYBACK_SLICE_BYTES], b"FRESH"]
    assert len(aborts) >= 1
    assert len(starts) >= 2


def test_stale_turn_complete_cleared_when_next_turn_starts():
    """Turn 1 completion must not linger once Turn 2 audio begins."""
    async def scenario():
        live = _live()
        live.audio_in_queue = asyncio.Queue()
        await _run_receive(live, [
            _msg(data=b"old-1", sc=_content(complete=True)),
            _msg(data=b"new-1"),
        ])
        assert live._turn_complete is False
        assert live.audio_in_queue.qsize() == 2

    asyncio.run(scenario())


def test_idle_interrupted_after_completed_turn_does_not_swallow_next_reply():
    """An idle/stray interrupted after a finished turn must not drop the next reply."""
    async def scenario():
        live = _live()
        live.audio_in_queue = asyncio.Queue()
        await _run_receive(live, [
            _msg(data=b"t1", sc=_content(complete=True)),
            _msg(sc=_content(interrupted=True)),
            _msg(data=b"valid-next-reply", sc=_content(complete=True)),
        ])
        queued = []
        while not live.audio_in_queue.empty():
            queued.append(live.audio_in_queue.get_nowait())
        assert queued == [b"valid-next-reply"]
        assert live._intake_quarantined is False

    asyncio.run(scenario())


def test_barge_in_diagnostics_and_concurrent_push_evaluate_safety():
    """Concurrent render pushes, mic evaluations, and turn resets stay race-free."""
    live = _live()
    errors = []
    stop_evt = threading.Event()
    pcm_slice = _to_i16(_synth_voice(960, 24000, seed=71)).tobytes()
    mic_frame = _to_i16(_synth_voice(1024, 16000, seed=72))

    def producer():
        try:
            while not stop_evt.is_set():
                live._echo_guard.push_render_pcm(pcm_slice)
                time.sleep(0.001)
        except Exception as exc:
            errors.append(exc)

    def consumer():
        try:
            live.set_speaking(True)
            for i in range(40):
                live._barge_in_passes(mic_frame)
                if i == 20:
                    live.set_speaking(False)
                    live.set_speaking(True)
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=producer)
    t2 = threading.Thread(target=consumer)
    t1.start()
    t2.start()
    t2.join(timeout=5.0)
    stop_evt.set()
    t1.join(timeout=5.0)

    assert not errors
    diag = live.barge_in_diagnostics()
    assert diag["frames_evaluated"] > 0
    assert diag["has_render"] is True


def test_quarantine_retains_delayed_obsolete_audio_up_to_2s_guard(monkeypatch):
    """Delayed stale chunks up to 2.0s after interruption remain quarantined."""
    assert main.INTERRUPT_STALE_AUDIO_GUARD_S == pytest.approx(2.0)
    live = _live()
    live.audio_in_queue = asyncio.Queue()
    clock = [100.0]
    monkeypatch.setattr(main.time, "monotonic", lambda: clock[0])

    live._active_response_open = True
    live._turn_already_completed = False
    live._accept_interruption(quarantine=True)

    clock[0] = 100.65
    assert live._is_intake_quarantined() is True
    clock[0] = 101.50
    assert live._is_intake_quarantined() is True

    clock[0] = 102.05
    assert live._is_intake_quarantined() is False
    assert live._interrupted_turn_pending is False


def test_diffuse_echo_spike_with_high_r2_does_not_bypass_confirmation():
    """Frames with r2 >= 0.50 never bypass 2-frame confirmation even when residual >= 0.08."""
    live = _live()
    guard = live._echo_guard
    spk_24k = _synth_voice(24000, 24000, seed=123, f0=205.0, rms_target=0.25)
    guard.push_render_samples_24k(spk_24k)

    echo_16k = _echo_from_24k(spk_24k, delay_ms=80.0, gain=1.2, reverb=True)[8192:8192 + 1024]
    usr_16k = _synth_voice(1024, 16000, seed=124, f0=112.0, rms_target=0.12)
    mixed = (echo_16k * 2.0 + usr_16k).astype(np.float32)

    fwd1, fl1, res1, r2_1 = guard.evaluate(mixed)
    assert 0.50 <= r2_1 < 0.80
    assert res1 >= main.BARGE_IN_IMMEDIATE_RMS
    assert fwd1 is False and fl1 is False
    assert guard._hits == 1

    # Frame 2: pure echo (r2 >= 0.80) resets hits and keeps gate blocked
    pure_echo = echo_16k.astype(np.float32)
    fwd2, fl2, _res2, r2_2 = guard.evaluate(pure_echo)
    assert r2_2 >= 0.80
    assert fwd2 is False and fl2 is False
    assert guard._hits == 0 and guard._hangover == 0


def test_immediate_high_snr_speech_does_not_flush_prior_echo_preroll():
    """Immediate 1-frame barge-in (prev_hits==0) must not flush stale echo preroll."""
    live = _live()
    guard = live._echo_guard
    spk_24k = _synth_voice(24000, 24000, seed=131, f0=205.0, rms_target=0.20)
    guard.push_render_samples_24k(spk_24k)

    # Immediate shout with distinct user pitch (r2 < 0.50): forward=True, flush_pr=False
    shout = _synth_voice(1024, 16000, seed=132, f0=112.0, rms_target=0.35)
    fwd, flush_pr, _res, r2 = guard.evaluate(shout.astype(np.float32))
    assert r2 < 0.50
    assert fwd is True and flush_pr is False

    # Gradual 2-frame onset (prev_hits 0->1->2): frame 2 flushes preroll
    guard.reset_turn_gates()
    quiet = _synth_voice(1024, 16000, seed=133, f0=112.0, rms_target=0.05)
    fwd_a, fl_a, _, _ = guard.evaluate(quiet.astype(np.float32))
    fwd_b, fl_b, _, _ = guard.evaluate(quiet.astype(np.float32))
    assert (fwd_a, fl_a) == (False, False)
    assert (fwd_b, fl_b) == (True, True)


def test_mute_and_listen_shutdown_clear_preroll_and_turn_gates(monkeypatch):
    """Muting or shutting down _listen_audio clears pre-roll, gates, and session state."""
    captured_cb = []
    stream_closed = threading.Event()

    class FakeInputStream:
        def __init__(self, **kwargs):
            captured_cb.append(kwargs["callback"])

        def __enter__(self):
            return self

        def __exit__(self, *args):
            stream_closed.set()

    monkeypatch.setattr(main, "sd", NS(InputStream=FakeInputStream))

    async def scenario():
        live = _live()
        live.out_queue = asyncio.Queue(maxsize=64)
        live._barge_in_mode = "open_mic"
        live.set_speaking(True)
        assert _controls(live) == []
        live._echo_guard.push_render_pcm(_to_i16(_synth_voice(960, 24000, seed=141, f0=205.0, rms_target=0.14)).tobytes())

        task = asyncio.create_task(live._listen_audio())
        for _ in range(50):
            if captured_cb:
                break
            await asyncio.sleep(0.01)
        assert captured_cb
        cb = captured_cb[0]

        # Hold frame 1 of gradual speech onset in _barge_preroll (_hits == 1)
        quiet = _to_i16(_synth_voice(1024, 16000, seed=142, f0=112.0, rms_target=0.05))
        cb(quiet, 1024, None, None)
        assert len(live._barge_preroll) == 1
        assert live._echo_guard._hits == 1

        # Muting clears _barge_preroll AND resets _EchoGuard turn gates
        live.ui.muted = True
        cb(_to_i16(np.zeros(1024)), 1024, None, None)
        assert len(live._barge_preroll) == 0
        assert live._echo_guard._hits == 0 and live._echo_guard._hangover == 0

        # Repopulate gates, then cancel _listen_audio -> finally clears cleanly
        live.ui.muted = False
        cb(quiet, 1024, None, None)
        assert len(live._barge_preroll) == 1
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert len(live._barge_preroll) == 0
        assert live._last_barge_flush_preroll is False
        assert live._echo_guard._hits == 0

        # Session reset clears render reference and remainder buffer
        live._echo_guard.push_render_pcm(b"\x01\x00\x02\x00")
        live._echo_guard.reset_session()
        assert live._echo_guard.has_active_reference() is False
        assert live._echo_guard._render_rem.size == 0

    asyncio.run(scenario())


def test_play_audio_shutdown_aborts_clears_reference_and_always_closes_stream(monkeypatch):
    """_play_audio finally aborts, clears _EchoGuard reference, and always closes stream."""
    events = []

    class BrokenStream:
        def __init__(self, **_kwargs):
            pass

        def start(self):
            events.append("start")

        def write(self, _chunk):
            events.append("write")

        def abort(self):
            events.append("abort_err")
            raise RuntimeError("paInternalError")

        def stop(self):
            events.append("stop_err")
            raise RuntimeError("paDeviceUnavailable")

        def close(self):
            events.append("close")

    monkeypatch.setattr(main, "sd", NS(RawOutputStream=BrokenStream))

    async def scenario():
        live = _live()
        live.audio_in_queue = asyncio.Queue()
        task = asyncio.create_task(live._play_audio())
        live.audio_in_queue.put_nowait(_to_i16(_synth_voice(960, 24000, seed=151)).tobytes())
        for _ in range(50):
            if "write" in events:
                break
            await asyncio.sleep(0.01)
        assert live._echo_guard.has_active_reference() is True
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert live._echo_guard.has_active_reference() is False
        assert "abort_err" in events and "stop_err" in events and events[-1] == "close"

    asyncio.run(scenario())



def _reflected_playback(seed=63, delay=207):
    rng = np.random.default_rng(seed)
    render = np.convolve(rng.normal(size=8192), [.2, .65, .2], "same") * .12
    render *= .7 + .3 * np.sin(np.arange(8192) * .005)
    frames = []
    for i in range(4):
        start = 4096 + 512 * i
        direct = render[start:start + 512]
        reflection = render[start - delay:start - delay + 512]
        echo = np.tanh((1 + i * .08) * direct * 8) / 8 + .85 * reflection
        frames.append(np.repeat(echo, 2).astype(np.float32))
    return np.repeat(render, 3), frames


@pytest.mark.parametrize("seed,delay", [(63, 207), (17, 153)])
def test_sustained_reflection_cannot_confirm_speech(seed, delay):
    render, frames = _reflected_playback(seed, delay)
    guard = _live()._echo_guard
    guard.push_render_samples_24k(render)
    decisions = [guard.evaluate(frame)[0] for frame in frames]
    assert decisions == [False] * len(frames)

    user = _synth_voice(4096, 16000, seed=198, f0=121, rms_target=.085)
    for playback_gain in (0, .8):
        guard.reset_turn_gates()
        decisions = [guard.evaluate(playback_gain * echo + voice)[0]
                     for echo, voice in zip(frames, user.reshape(4, -1))]
        assert any(decisions[:2]) and all(decisions[2:])

    # Quiet double-talk can retain substantial render correlation on confirmation.
    guard.reset_turn_gates()
    quiet = _synth_voice(4096, 16000, seed=198, f0=121, rms_target=.025)
    results = [guard.evaluate(echo + voice)
               for echo, voice in zip(frames, quiet.reshape(4, -1))]
    assert [forward for forward, *_ in results] == [False, True, True, True]
    assert any(forward and r2 >= .50 for forward, _, _, r2 in results)


def test_only_candidate_onset_reaches_provider_and_abort_tail_is_filtered(monkeypatch):
    async def scenario():
        live = _live()
        mic, stream = await _mic_stream(monkeypatch, live, mode="open_mic")
        render, frames = _reflected_playback()
        live.set_speaking(True)
        live._echo_guard.push_render_samples_24k(render)
        captured = []

        async def capture(*, audio=None, audio_stream_end=False):
            if audio_stream_end:
                return
            captured.append(audio.data)

        live.session = NS(send_realtime_input=capture)
        live._send_lock = asyncio.Lock()
        sender = asyncio.create_task(live._send_realtime())
        echo = _to_i16(np.repeat(render[::3][4096:4608], 2))
        onset = [_to_i16(_synth_voice(1024, 16000, seed=i, rms_target=.035))
                 for i in (45, 46)]
        try:
            for data in (echo, *onset):
                stream.callback(data, 1024, None, None)
                await _drain()
            assert captured == [frame.tobytes() for frame in onset]
            live._accept_interruption()
            captured.clear()
            stream.callback(_to_i16(frames[0]), 1024, None, None)
            stream.callback(onset[0], 1024, None, None)
            await _drain()
            assert captured == [onset[0].tobytes()]

            # At reference expiry this very same PCM follows normal idle input.
            clock = MagicMock(wraps=time)
            clock.monotonic.return_value = time.monotonic() + main.BARGE_IN_REF_ACTIVE_TTL_S
            monkeypatch.setattr(main, "time", clock)
            tail = _to_i16(frames[0])
            stream.callback(tail, 1024, None, None)
            await _drain()
            assert captured[-1] == tail.tobytes()
        finally:
            for task in (mic, sender):
                task.cancel()
            await asyncio.gather(mic, sender, return_exceptions=True)

    asyncio.run(scenario())

def test_provider_activity_from_forwarded_pcm_interrupts_and_recovers(monkeypatch):
    """Toy VAD: an audible delivered frame during output interrupts once per turn."""
    async def scenario():
        live = _live()
        live.audio_in_queue = asyncio.Queue()
        mic, stream = await _mic_stream(monkeypatch, live, mode="open_mic")
        render, echoes = _reflected_playback()
        reply = _to_i16(render).tobytes()
        events = asyncio.Queue()
        captures = []
        writes = bytearray()
        aborted = threading.Event()
        at_end = threading.Event()
        release = threading.Event()

        class Output:
            def __init__(self, **kwargs):
                pass

            def start(self):
                aborted.clear()

            def write(self, data):
                writes.extend(data)
                if len(writes) == len(reply):
                    at_end.set()
                    assert release.wait(5)

            def abort(self):
                aborted.set()

            def close(self):
                pass

        class Provider:
            listening_for_interrupt = False

            async def receive(self):
                while True:
                    yield await events.get()

            async def send_realtime_input(self, *, audio=None, audio_stream_end=False):
                if audio_stream_end or audio is None:
                    return
                samples = np.frombuffer(audio.data, dtype="<i2").astype(float)
                if np.sqrt(np.mean(samples ** 2)) > 32768 * .012:
                    captures.append(audio.data)
                    if self.listening_for_interrupt:
                        self.listening_for_interrupt = False
                        events.put_nowait(_msg(sc=_content(interrupted=True)))
                        events.put_nowait(_msg(sc=_content(complete=True)))

        monkeypatch.setattr(main.sd, "RawOutputStream", Output, raising=False)
        live.session = Provider()
        live._send_lock = asyncio.Lock()
        live._ready = True
        tasks = [mic, asyncio.create_task(live._play_audio()),
                 asyncio.create_task(live._receive_audio()), asyncio.create_task(live._send_realtime())]
        voice = _synth_voice(1024, 16000, seed=71, rms_target=.18)
        mixed = _to_i16(echoes[0] + voice)
        try:
            for cycle in range(2):
                at_end.clear()
                release.clear()
                writes.clear()
                events.put_nowait(_msg(data=reply))
                assert await asyncio.to_thread(at_end.wait, 5)
                assert writes == reply
                live.session.listening_for_interrupt = True
                for echo in echoes:
                    stream.callback(_to_i16(echo), 1024, None, None)
                    await _drain()
                assert live._playback_epoch == cycle
                assert not captures
                stream.callback(mixed, 1024, None, None)
                await _drain(10)
                assert live._playback_epoch == cycle + 1
                assert captures == [mixed.tobytes()]
                release.set()
                assert await asyncio.to_thread(aborted.wait, 5)
                captures.clear()
                stream.callback(_to_i16(echoes[-1]), 1024, None, None)
                await _drain()
                assert not captures
        finally:
            release.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(scenario())
