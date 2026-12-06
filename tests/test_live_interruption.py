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


async def _mic_stream(monkeypatch, live):
    captured = []

    class FakeSD:
        @staticmethod
        def InputStream(**kwargs):
            stream = _InputStream(**kwargs)
            captured.append(stream)
            return stream

    monkeypatch.setattr(main, "sd", FakeSD)
    monkeypatch.setattr(main, "_wake_recording_active", lambda: False)
    live.out_queue = asyncio.Queue(maxsize=64)
    task = asyncio.create_task(live._listen_audio())
    for _ in range(500):
        if captured:
            break
        await asyncio.sleep(0.001)
    assert captured, "mic stream never opened"
    return task, captured[0]


async def _drain(loop_count: int = 3):
    for _ in range(loop_count):
        await asyncio.sleep(0)


# ─────────────────────────────────────────────────────────────────────────────
# Group A — voice activity and input gating
# ─────────────────────────────────────────────────────────────────────────────

def test_barge_gate_adapt_window_blocks_everything_including_loud_speech():
    """The first BARGE_IN_ADAPT_S of a response is echo-learning only."""
    live = _live()
    live.set_speaking(True)                       # starts the adapt window
    assert live._barge_in_passes(_frame(0.30)) is False   # loud speech too
    assert live._barge_in_passes(_frame(0.05)) is False   # acoustic echo
    assert live._barge_in_passes(_frame(0.01)) is False   # room noise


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
    """End-to-end callback: echo dropped, speech delivered during playback."""
    async def scenario():
        live = _live()
        task, stream = await _mic_stream(monkeypatch, live)
        live.set_speaking(True)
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
