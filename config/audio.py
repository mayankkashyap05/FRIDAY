# FRIDAY — playback release policy & wake-word-gated barge-in
#
# Shared between main.py (the live audio path) and the UI layer so the numbers
# cannot drift apart. Pure stdlib; safe to import anywhere.

#: How long the audio queue must stay empty before the turn is considered
#: finished. The old code released on a single `audio_in_queue.empty()` sample,
#: which is true between *every* chunk at the network's natural pacing — so a
#: reply could be cut off mid-sentence.
AUDIO_END_GRACE_S = 0.35

#: Hard ceiling on the "speaking" flag when a turn never reports completion
#: (e.g. the socket dies mid-reply). The old timeout was 25s, which is longer
#: than a typical spoken reply, so the watchdog fired at the *end* of normal
#: replies rather than as a genuine backstop.
SPEAKING_WATCHDOG_S = 8.0

#: How often the watchdog samples. Kept small so the release is prompt.
SPEAKING_WATCHDOG_TICK_S = 0.5

#: Playback slice size (bytes) written to the speaker per PortAudio write call.
#: 1920 bytes = 960 samples = 40 ms @ 24 kHz int16 mono (exact multiple of 2
#: bytes/sample and 3:1 24kHz->8kHz echo-reference decimation). Smaller slices
#: keep mid-chunk barge-in cancellation bounded to <= ~40 ms instead of waiting
#: up to 1+ second for a whole provider PCM payload to drain.
PLAYBACK_SLICE_BYTES = 1920

#: Suggested PortAudio output stream latency (seconds). Sounddevice defaults to
#: 'high' (~200-400 ms WASAPI buffer); 60 ms cuts interruption stop lag while
#: retaining comfortable jitter headroom above 40 ms slice writes.
PLAYBACK_OUTPUT_LATENCY_S = 0.06

# ── Barge-in policy ──────────────────────────────────────────────────────────
#: How FRIDAY handles the microphone while it is speaking:
#:   wake_word — local "Hey Friday" detector active; ambient speech/noise never
#:               reaches Gemini Live; wake word flushes playback and releases
#:               the ring buffer's post-wake audio as the next command.
#:   open_mic  — legacy echo-gated direct barge-in (for headphone users).
#:   disabled  — no interruption of playback at all.
BARGE_IN_MODES = ("wake_word", "open_mic", "disabled")
DEFAULT_BARGE_IN_MODE = "wake_word"


def normalize_barge_in_mode(value) -> str:
    """Return a valid barge-in mode, defaulting to ``wake_word``."""
    text = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    return text if text in BARGE_IN_MODES else DEFAULT_BARGE_IN_MODE


#: Rolling mic ring capacity (seconds of 16 kHz int16 mono) feeding the
#: zero-clip handoff from wake detection to Live API forwarding. 0.5–1.5 s
#: covers the detector's patience window plus continuous "Hey Friday, <cmd>".
WAKE_RING_SECONDS = 1.0
WAKE_RING_MAX_SECONDS = 1.5
#: How much of the ring tail (seconds) is replayed to Gemini on wake interrupt.
#: The local detector fires near the end of the phrase, so replaying ~0.25 s
#: finishes "Friday" and never clips the first syllable of the new command.
WAKE_TAIL_KEEP_S = 0.25

#: Additional wake confidence threshold while FRIDAY is playing audio.
#: Kept at 0.0 deliberately: live Windows testing confirmed 0.46 / 0.59
#: detections were genuine user barge-ins against a calibrated 0.40 base
#: threshold, so raising it would miss real interrupts. Playback-reference
#: AEC, the external-feed mic router and the post-trigger cooldown provide
#: the false-trigger protection instead.
WAKE_INTERRUPT_THRESHOLD_DELTA = 0.0
WAKE_INTERRUPT_COOLDOWN_S = 1.2

#: Short windows around playback transitions. After speech ends, keep the
#: wake detector (and AEC reference) armed but hold the Live mic closed so
#: room chatter or speaker tail cannot start an unintended turn.
POST_TTS_ECHO_GUARD_S = 0.45
#: Drop in-flight provider audio from a locally cancelled turn for at most
#: this long, until the provider's `interrupted` / `turn_complete` arrives.
STALE_PLAYBACK_DROP_S = 0.45

#: Optional voice-identity gate for wake-word interrupts (off by default).
WAKE_VOICE_IDENTITY_DEFAULT = False
DEFAULT_VOICE_PROFILES_PATH = "models/voice_profiles.json"

__all__ = [
    "AUDIO_END_GRACE_S",
    "SPEAKING_WATCHDOG_S",
    "SPEAKING_WATCHDOG_TICK_S",
    "PLAYBACK_SLICE_BYTES",
    "PLAYBACK_OUTPUT_LATENCY_S",
    "BARGE_IN_MODES",
    "DEFAULT_BARGE_IN_MODE",
    "normalize_barge_in_mode",
    "WAKE_RING_SECONDS",
    "WAKE_RING_MAX_SECONDS",
    "WAKE_TAIL_KEEP_S",
    "WAKE_INTERRUPT_THRESHOLD_DELTA",
    "WAKE_INTERRUPT_COOLDOWN_S",
    "POST_TTS_ECHO_GUARD_S",
    "STALE_PLAYBACK_DROP_S",
    "WAKE_VOICE_IDENTITY_DEFAULT",
    "DEFAULT_VOICE_PROFILES_PATH",
]
