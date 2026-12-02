#!/usr/bin/env python3
"""
Real-time audio relay for LMS waveinput (parec -> rtrelay -> LMS).

The input is a live source: parec delivers audio at the PulseAudio sink clock,
the players consume it at their DAC clock. Nothing downstream ever applies
back-pressure in normal operation (LMS + player buffers hold many seconds), so
the amount of audio buffered in the players is simply

    pre-roll + audio produced by us - audio played by the DAC

This script keeps that cushion stable:

  1. Pre-roll: PREROLL_MS of silence is written before any real audio. The
     players start on it immediately and the live audio follows behind it, so
     every player permanently holds a ~PREROLL_MS cushion. Input hiccups
     shorter than that are inaudible instead of causing an output underrun
     (which makes LMS pause and rebuffer for 1-3 s).

  2. No silence for short input gaps: PulseAudio delivers in ~10-20 ms blocks
     and occasionally later. Those gaps are absorbed by the cushion. Silence is
     only inserted when the input has been missing for GAP_SILENCE_AFTER_MS
     (e.g. the sink was suspended), and only as much as needed to keep up with
     the wall clock.

  3. Gentle clock-drift correction: produced audio (sent + locally buffered)
     is compared to the wall clock. A P-controller adjusts the resampling
     ratio by at most MAX_RATE_ADJUST (0.2 % ≈ 3.5 cent, inaudible). The
     resampler is phase-continuous across blocks and bit-exact at ratio 1.0,
     so it does not produce block-boundary artefacts.

Log file: /tmp/rtrelay.log (override with RTRELAY_LOG)
"""

import os
import sys
import time
import threading
import logging
import numpy as np

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
SAMPLE_RATE      = 44100
CHANNELS         = 2
BYTES_PER_SAMPLE = 2                                    # s16le
BYTES_PER_FRAME  = CHANNELS * BYTES_PER_SAMPLE          # 4
BYTES_PER_SEC    = SAMPLE_RATE * BYTES_PER_FRAME        # 176400

PREROLL_MS           = 500      # silence cushion written before the live audio
GAP_SILENCE_AFTER_MS = 300      # only fill input gaps with silence after this long (< PREROLL_MS)

MAX_BUFFER_MS    = 2000         # local buffer cap (only reached if LMS stops reading)
MAX_BUFFER       = BYTES_PER_SEC * MAX_BUFFER_MS // 1000
MAX_TAKE_FRAMES  = SAMPLE_RATE // 10                    # process at most 100 ms per write
READ_SIZE        = 65536

# P-controller for clock drift correction
Kp               = 0.005        # 1 s error -> 0.5 % (clamped), time constant ~200 s
MAX_RATE_ADJUST  = 0.002        # clamp to ±0.2 %

LOG_INTERVAL_S   = 10
STALL_WARN_MS    = 200
GAP_LOG_MS       = 100
LOG_FILE         = os.environ.get("RTRELAY_LOG", "/tmp/rtrelay.log")

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
log = logging.getLogger("rtrelay")
log.setLevel(logging.DEBUG)
fmt = logging.Formatter("%(asctime)s %(levelname)-5s %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")
for handler in (logging.FileHandler(LOG_FILE), logging.StreamHandler(sys.stderr)):
    handler.setFormatter(fmt)
    log.addHandler(handler)

# ---------------------------------------------------------------------------
# Shared state
# ---------------------------------------------------------------------------
buf  = bytearray()
cond = threading.Condition()
eof  = threading.Event()

shared = {
    "first_data_time" : None,   # monotonic time the first input block arrived
    "reanchor"        : False,  # set after drops: reset the drift reference
}

stats = {
    "bytes_sent"       : 0,
    "total_dropped_ms" : 0,
    "drop_events"      : 0,
    "total_stalls"     : 0,
    "total_silence_ms" : 0,
    "gap_events"       : 0,      # input gaps >= GAP_LOG_MS
    "max_buffer_ms"    : 0,
}


# ---------------------------------------------------------------------------
# Resampler — phase-continuous linear interpolation, stereo s16le
# ---------------------------------------------------------------------------
class Resampler:
    """
    Streams blocks of arbitrary size. The last input frame of the previous
    block is kept so interpolation is continuous across block boundaries.
    With rate_adjust == 0 the output equals the input (delayed by one frame).
    """

    def __init__(self):
        self.reset()

    def reset(self):
        self.prev = np.zeros((1, CHANNELS), dtype=np.float64)
        self.pos  = 0.0

    def process(self, data: bytes, rate_adjust: float) -> bytes:
        x_in = np.frombuffer(data, dtype='<i2').reshape(-1, CHANNELS)
        n = len(x_in)
        if n == 0:
            return b""
        x = np.concatenate([self.prev, x_in.astype(np.float64)])   # n + 1 frames
        step = 1.0 / (1.0 + rate_adjust)   # input frames per output frame

        n_out = int(np.ceil((n - self.pos) / step)) if self.pos < n else 0
        if n_out > 0 and self.pos + (n_out - 1) * step >= n:
            n_out -= 1

        t = self.pos + step * np.arange(n_out)
        i = t.astype(np.int64)
        f = (t - i)[:, None]
        y = x[i] * (1.0 - f) + x[i + 1] * f

        self.pos  = self.pos + n_out * step - n
        self.prev = x[n:n + 1]
        return np.clip(np.rint(y), -32768, 32767).astype('<i2').tobytes()


# ---------------------------------------------------------------------------
# Input thread — drains parec, discards excess
# ---------------------------------------------------------------------------
def drain_input():
    stdin = sys.stdin.buffer
    while True:
        data = stdin.read1(READ_SIZE)
        if not data:
            eof.set()
            with cond:
                cond.notify()
            return
        now = time.monotonic()
        with cond:
            if shared["first_data_time"] is None:
                shared["first_data_time"] = now
            buf.extend(data)
            buf_ms = len(buf) * 1000 // BYTES_PER_SEC
            if buf_ms > stats["max_buffer_ms"]:
                stats["max_buffer_ms"] = buf_ms
            if len(buf) > MAX_BUFFER:
                trim  = len(buf) - MAX_BUFFER
                trim += (-trim) % BYTES_PER_FRAME            # keep frame alignment
                dropped = trim * 1000 // BYTES_PER_SEC
                del buf[:trim]
                stats["total_dropped_ms"] += dropped
                stats["drop_events"]      += 1
                shared["reanchor"]         = True
                log.warning(f"DROP  LMS not reading, buffer was {buf_ms}ms → dropped {dropped}ms "
                            f"(total: {stats['drop_events']} events, "
                            f"{stats['total_dropped_ms']}ms)")
            cond.notify()


# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------
out = sys.stdout.buffer


def write_out(chunk: bytes) -> float:
    """Write chunk to stdout, return stall duration in ms."""
    t0 = time.monotonic()
    out.write(chunk)
    out.flush()
    stats["bytes_sent"] += len(chunk)
    return (time.monotonic() - t0) * 1000


def write_silence(frames: int) -> None:
    while frames > 0:
        n = min(frames, MAX_TAKE_FRAMES)
        write_out(bytes(n * BYTES_PER_FRAME))
        frames -= n


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
threading.Thread(target=drain_input, daemon=True, name="drain").start()
log.info(f"rtrelay started  PREROLL={PREROLL_MS}ms  GAP_SILENCE_AFTER={GAP_SILENCE_AFTER_MS}ms  "
         f"Kp={Kp}  MAX_RATE=±{MAX_RATE_ADJUST*100:.2f}%  MAX_BUFFER={MAX_BUFFER_MS}ms  "
         f"log={LOG_FILE}")

resampler       = Resampler()
produced_frames = 0      # real audio (after resampling) + gap silence, since first input
offset_s        = 0.0    # drift reference offset (changed on re-anchor)
gap_start       = None
last_stats      = time.monotonic()
rate_sum        = 0.0    # sum(rate_adjust * frames) for the stats interval
rate_frames     = 0
err_s           = 0.0

try:
    write_silence(SAMPLE_RATE * PREROLL_MS // 1000)

    while True:
        with cond:
            if len(buf) < BYTES_PER_FRAME and not eof.is_set():
                cond.wait(timeout=0.02)
            avail = len(buf) - len(buf) % BYTES_PER_FRAME
            take  = min(avail, MAX_TAKE_FRAMES * BYTES_PER_FRAME)
            data  = bytes(buf[:take])
            del buf[:take]
            buf_frames = len(buf) // BYTES_PER_FRAME
            anchor     = shared["first_data_time"]
            reanchor   = shared["reanchor"]
            shared["reanchor"] = False

        if not data and eof.is_set():
            break
        if anchor is None:
            continue

        now = time.monotonic()
        # Drift error in seconds: positive = more audio produced than wall-clock elapsed
        err_s = (produced_frames + buf_frames) / SAMPLE_RATE - (now - anchor) - offset_s
        if reanchor:
            offset_s += err_s
            log.info(f"REANCHOR drift reference reset by {err_s*1000:+.0f}ms")
            err_s = 0.0

        if data:
            # ---- Resume after a gap ----
            if gap_start is not None:
                gap_ms = (now - gap_start) * 1000
                if gap_ms >= GAP_LOG_MS:
                    stats["gap_events"] += 1
                    log.info(f"GAP    input resumed after {gap_ms:.0f}ms")
                gap_start = None

            # ---- P-controller drift correction ----
            rate_adjust = max(-MAX_RATE_ADJUST, min(MAX_RATE_ADJUST, -err_s * Kp))
            chunk       = resampler.process(data, rate_adjust)
            frames_out  = len(chunk) // BYTES_PER_FRAME

            stall_ms = write_out(chunk)
            produced_frames += frames_out
            rate_sum        += rate_adjust * frames_out
            rate_frames     += frames_out

            if stall_ms > STALL_WARN_MS:
                stats["total_stalls"] += 1
                log.warning(f"STALL LMS blocked for {stall_ms:.0f}ms  "
                            f"local_buffer={buf_frames*1000//SAMPLE_RATE}ms  "
                            f"stalls={stats['total_stalls']}")

        else:
            # ---- No input: rely on the pre-roll cushion, fill with silence only for long gaps ----
            if gap_start is None:
                gap_start = now
            if (now - gap_start) * 1000 >= GAP_SILENCE_AFTER_MS and err_s < 0:
                frames = int(-err_s * SAMPLE_RATE)
                if frames > 0:
                    write_silence(frames)
                    produced_frames         += frames
                    stats["total_silence_ms"] += frames * 1000 // SAMPLE_RATE
                    resampler.reset()

        # ---- Periodic stats ----
        if now - last_stats >= LOG_INTERVAL_S:
            avg_ppm = (rate_sum / rate_frames * 1e6) if rate_frames else 0.0
            with cond:
                peak_buf = stats["max_buffer_ms"]
                stats["max_buffer_ms"] = 0
            gap_ms     = (now - gap_start) * 1000 if gap_start else 0
            gap_status = f"  *** IN GAP {gap_ms:.0f}ms ***" if gap_ms >= GAP_LOG_MS else ""
            log.info(f"STATS drift={err_s*1000:+.0f}ms  rate={avg_ppm:+.0f}ppm  "
                     f"local_buf={buf_frames*1000//SAMPLE_RATE}ms  peak_buf={peak_buf}ms  "
                     f"gaps={stats['gap_events']}  silence={stats['total_silence_ms']}ms  "
                     f"stalls={stats['total_stalls']}  "
                     f"drops={stats['drop_events']} ({stats['total_dropped_ms']}ms)  "
                     f"sent={stats['bytes_sent']/BYTES_PER_SEC:.1f}s{gap_status}")
            rate_sum    = 0.0
            rate_frames = 0
            last_stats  = now

except (BrokenPipeError, KeyboardInterrupt):
    pass

log.info(f"rtrelay stopped  stalls={stats['total_stalls']}  "
         f"drops={stats['drop_events']} ({stats['total_dropped_ms']}ms)  "
         f"silence={stats['total_silence_ms']}ms  gaps={stats['gap_events']}")
