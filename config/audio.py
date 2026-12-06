# FRIDAY — playback release policy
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

__all__ = [
    "AUDIO_END_GRACE_S",
    "SPEAKING_WATCHDOG_S",
    "SPEAKING_WATCHDOG_TICK_S",
    "PLAYBACK_SLICE_BYTES",
    "PLAYBACK_OUTPUT_LATENCY_S",
]
