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
     is compared to the wall clock. A PI-controller adjusts the resampling
     ratio by at most MAX_RATE_ADJUST (0.3 % ≈ 5 cent, inaudible). The
     integral part learns the constant clock difference, so the cushion stays
     at PREROLL_MS instead of being shifted by it. The learned value is saved
     to STATE_FILE and reused on the next start. The resampler is
     phase-continuous across blocks and bit-exact at ratio 1.0, so it does not
     produce block-boundary artefacts.

Configuration (environment variables, set by WAVIN.pm from the plugin
settings or taken from the container environment):

  RTRELAY_PREROLL_MS            cushion in ms                     (default 500)
  RTRELAY_GAP_SILENCE_AFTER_MS  fill input gaps after this long   (default 60 % of pre-roll)
  RTRELAY_MAX_RATE_PPM          max. drift correction in ppm      (default 3000)
  RTRELAY_LOG                   log file                          (default /tmp/rtrelay.log)
  RTRELAY_STATE                 learned clock drift               (default /tmp/rtrelay.state)
"""

import os
import sys
import json
import time
import threading
import logging
import logging.handlers
import numpy as np


def env_int(name: str, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(os.environ.get(name, "").strip())))
    except ValueError:
        return default

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
SAMPLE_RATE      = 44100
CHANNELS         = 2
BYTES_PER_SAMPLE = 2                                    # s16le
BYTES_PER_FRAME  = CHANNELS * BYTES_PER_SAMPLE          # 4
BYTES_PER_SEC    = SAMPLE_RATE * BYTES_PER_FRAME        # 176400

PREROLL_MS           = env_int("RTRELAY_PREROLL_MS", 500, 0, 10000)
GAP_SILENCE_AFTER_MS = env_int("RTRELAY_GAP_SILENCE_AFTER_MS", max(100, PREROLL_MS * 6 // 10), 50, 10000)

# Local buffer cap, only reached while LMS does not read. When LMS resumes, this
# backlog refills the players' cushion; anything older would only add latency.
# The extra 500 ms keep normal back-pressure from LMS clear of the cap.
MAX_BUFFER_MS    = max(PREROLL_MS + 500, 1000)
DROP_LOG_QUIET_S = 1.0          # a drop episode ends after this long without drops

STARTUP_WAIT_S         = 2.0    # wait this long for parec's first data before the pre-roll
STARTUP_SETTLE_S       = 0.3    # then collect the start-up burst for this long
STARTUP_BACKLOG_MIN_MS = 20     # discard the backlog only if it is at least this large
MAX_BUFFER       = BYTES_PER_SEC * MAX_BUFFER_MS // 1000
MAX_TAKE_FRAMES  = SAMPLE_RATE // 10                    # process at most 100 ms per write
READ_SIZE        = 65536

# PI-controller for clock drift correction
Kp               = 0.01         # 100 ms error -> 0.1 %, time constant ~100 s
Ki               = 4e-5         # integral gain (damping ~0.8)
MAX_RATE_ADJUST  = env_int("RTRELAY_MAX_RATE_PPM", 3000, 0, 20000) / 1e6

LOG_INTERVAL_S   = 10
STATE_SAVE_S     = 60           # save learned drift every minute ...
STATE_MIN_RUN_S  = 300          # ... once the stream has run long enough to trust it
STALL_WARN_MS    = 200
GAP_LOG_MS       = 100
LOG_FILE         = os.environ.get("RTRELAY_LOG") or "/tmp/rtrelay.log"
STATE_FILE       = os.environ.get("RTRELAY_STATE") or "/tmp/rtrelay.state"

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
log = logging.getLogger("rtrelay")
log.setLevel(logging.DEBUG)
fmt = logging.Formatter("%(asctime)s %(levelname)-5s %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")
for handler in (logging.handlers.RotatingFileHandler(LOG_FILE, maxBytes=5_000_000, backupCount=1),
                logging.StreamHandler(sys.stderr)):
    handler.setFormatter(fmt)
    log.addHandler(handler)


# ---------------------------------------------------------------------------
# Learned clock drift — persisted between streams
# ---------------------------------------------------------------------------
def load_drift_rate() -> float:
    try:
        with open(STATE_FILE) as f:
            rate = float(json.load(f)["rate_ppm"]) / 1e6
        return max(-MAX_RATE_ADJUST, min(MAX_RATE_ADJUST, rate))
    except (OSError, ValueError, KeyError, TypeError):
        return 0.0


def save_drift_rate(rate: float) -> None:
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"rate_ppm": round(rate * 1e6, 1),
                       "updated": time.strftime("%Y-%m-%d %H:%M:%S")}, f)
        os.replace(tmp, STATE_FILE)
    except OSError as e:
        log.warning(f"STATE could not save {STATE_FILE}: {e}")

# ---------------------------------------------------------------------------
# Shared state
# ---------------------------------------------------------------------------
buf  = bytearray()
cond = threading.Condition()
eof  = threading.Event()

shared = {
    "first_data_time" : None,   # monotonic time the first input block arrived
    "reanchor"        : False,  # set after drops: reset the drift reference
    "drop_start"      : None,   # monotonic time the current drop episode began
    "drop_bytes"      : 0,      # bytes discarded in the current episode
    "drop_last"       : 0.0,    # monotonic time of the latest drop
}

stats = {
    "bytes_sent"       : 0,
    "dropped_bytes"    : 0,
    "drop_events"      : 0,      # episodes in which LMS stopped reading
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
                del buf[:trim]
                stats["dropped_bytes"] += trim
                shared["reanchor"]      = True
                # One message per episode — parec delivers in tiny pieces, logging
                # each trim would flood the log while LMS hangs.
                if shared["drop_start"] is None:
                    shared["drop_start"] = now
                    shared["drop_bytes"] = 0
                    stats["drop_events"] += 1
                    log.warning(f"DROP  LMS not reading, local buffer full ({MAX_BUFFER_MS}ms) "
                                f"→ discarding oldest audio until it reads again")
                shared["drop_bytes"] += trim
                shared["drop_last"]   = now
            elif shared["drop_start"] is not None and now - shared["drop_last"] >= DROP_LOG_QUIET_S:
                log.warning(f"DROP  ended after {shared['drop_last'] - shared['drop_start']:.1f}s, "
                            f"discarded {shared['drop_bytes'] * 1000 // BYTES_PER_SEC}ms "
                            f"(episodes: {stats['drop_events']}, "
                            f"total: {stats['dropped_bytes'] * 1000 // BYTES_PER_SEC}ms)")
                shared["drop_start"] = None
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

resampler       = Resampler()
produced_frames = 0      # real audio (after resampling) + gap silence, since first input
offset_s        = 0.0    # drift reference offset (changed on re-anchor)
i_term          = load_drift_rate()   # integral part = learned clock drift correction
gap_start       = None
start_time      = time.monotonic()
last_stats      = start_time
last_save       = start_time
last_ctrl       = None   # time of the last controller update
rate_sum        = 0.0    # sum(rate_adjust * frames) for the stats interval
rate_frames     = 0
err_s           = 0.0

log.info(f"rtrelay started  PREROLL={PREROLL_MS}ms  GAP_SILENCE_AFTER={GAP_SILENCE_AFTER_MS}ms  "
         f"MAX_RATE=±{MAX_RATE_ADJUST*1e6:.0f}ppm  learned_drift={i_term*1e6:+.0f}ppm  "
         f"MAX_BUFFER={MAX_BUFFER_MS}ms  log={LOG_FILE}  state={STATE_FILE}")

try:
    # ---- Discard the start-up backlog ----
    # parec starts together with this script and fills the pipe while Python
    # and numpy are still loading. That audio arrives in one burst, is already
    # late, and would otherwise add its age to the latency and look like clock
    # drift to the controller. Keep only what is not older than real time.
    with cond:
        cond.wait_for(lambda: shared["first_data_time"] is not None or eof.is_set(),
                      timeout=STARTUP_WAIT_S)
    if shared["first_data_time"] is not None:
        time.sleep(STARTUP_SETTLE_S)
        with cond:
            elapsed = time.monotonic() - shared["first_data_time"]
            excess  = len(buf) - int(elapsed * SAMPLE_RATE) * BYTES_PER_FRAME
            excess -= excess % BYTES_PER_FRAME
            if excess * 1000 // BYTES_PER_SEC >= STARTUP_BACKLOG_MIN_MS:
                del buf[:excess]
                stats["max_buffer_ms"] = len(buf) * 1000 // BYTES_PER_SEC
                log.info(f"START  discarded {excess * 1000 // BYTES_PER_SEC}ms of backlog "
                         f"queued while starting up")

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
            if abs(err_s) >= 0.1:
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

            # ---- PI-controller drift correction ----
            # Integrate only while audio flows, so gaps do not wind up the integral.
            dt = min(now - last_ctrl, 0.1) if last_ctrl is not None else 0.0
            last_ctrl   = now
            i_term      = max(-MAX_RATE_ADJUST, min(MAX_RATE_ADJUST, i_term - Ki * err_s * dt))
            rate_adjust = max(-MAX_RATE_ADJUST, min(MAX_RATE_ADJUST, i_term - Kp * err_s))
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
            last_ctrl = None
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
                     f"learned={i_term*1e6:+.0f}ppm  "
                     f"local_buf={buf_frames*1000//SAMPLE_RATE}ms  peak_buf={peak_buf}ms  "
                     f"gaps={stats['gap_events']}  silence={stats['total_silence_ms']}ms  "
                     f"stalls={stats['total_stalls']}  "
                     f"drops={stats['drop_events']} ({stats['dropped_bytes'] * 1000 // BYTES_PER_SEC}ms)  "
                     f"sent={stats['bytes_sent']/BYTES_PER_SEC:.1f}s{gap_status}")
            rate_sum    = 0.0
            rate_frames = 0
            last_stats  = now

        if now - last_save >= STATE_SAVE_S and now - start_time >= STATE_MIN_RUN_S:
            save_drift_rate(i_term)
            last_save = now

except (BrokenPipeError, KeyboardInterrupt):
    pass

if time.monotonic() - start_time >= STATE_MIN_RUN_S:
    save_drift_rate(i_term)
log.info(f"rtrelay stopped  learned_drift={i_term*1e6:+.0f}ppm  stalls={stats['total_stalls']}  "
         f"drops={stats['drop_events']} ({stats['dropped_bytes'] * 1000 // BYTES_PER_SEC}ms)  "
         f"silence={stats['total_silence_ms']}ms  gaps={stats['gap_events']}")
logging.shutdown()
# Skip interpreter finalization: the drain thread may still block in a read on
# stdin, and flushing stdout to a closed pipe would raise again. Every write
# has already been flushed.
os._exit(0)
