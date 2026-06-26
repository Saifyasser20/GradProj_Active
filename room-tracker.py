"""
room-tracker.py  –  Active Indoor Tracking Server  (v3)

Architecture: Separated ingestion / evaluation pipeline
════════════════════════════════════════════════════════

INGESTION LAYER  (/update POST, per packet)
  • Stores raw RSSI and updates per-sensor EMA.
  • No room-decision logic. Returns in < 1 ms.
  • Does NOT trigger any WebSocket emission.

EVALUATION LAYER  (background thread, every EVAL_INTERVAL = 200 ms)
  • Evaluates every active device on a consistent schedule.
  • All devices are processed on the same clock — no packet-arrival bias.
  • Uses EMA values (O(1) to read) for smooth, noise-filtered room scores.
  • Detects room changes and hold-timeout expiry.
  • Emits device_moved / device_left outside all locks.

Why the separation matters
  • A sensor that posts 10 packets/s no longer gets 10× more evaluation
    chances than a sensor that posts 1 packet/s.
  • A device that goes idle is still evaluated on every scheduler tick.
  • The POST handler is a pure data sink — faster, simpler, non-blocking.
  • Deterministic 200 ms cadence: any genuine room change is detected within
    EVAL_INTERVAL of enough evidence accumulating.

Hysteresis (preserved from v2 design review)
  • MIN_SAMPLES_FOR_SWITCH = 2  – blocks single-packet spikes
  • Adaptive confirmation delay  – faster for strong signals, slower for weak
  • Post-switch settling bias    – prevents flapping after genuine moves
  • EMA dampening (α = 0.4)     – spike magnitude reduced before hitting logic

WebSocket events
  • device_moved : one device changed rooms
  • device_left  : one device's hold timeout expired (device disappeared)

REST endpoint
  • GET /devices : full device list; used for initial load and 10 s fallback
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Optional

from flask import Flask, jsonify, render_template, request
from flask_socketio import SocketIO

# ── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)

# ── Flask + Socket.IO ─────────────────────────────────────────────────────────
app = Flask(__name__)
app.config["SECRET_KEY"] = "indoor-tracking-secret"
socketio = SocketIO(
    app,
    cors_allowed_origins="*",
    async_mode="threading",
    logger=False,
    engineio_logger=False,
)

# ── Debug-page infrastructure ─────────────────────────────────────────────────
_debug_clients:  int   = 0          # how many /debug pages are open
_debug_lock:     threading.Lock     = threading.Lock()
_last_eval_ms:   float = 0.0        # last evaluation-cycle wall time (ms)


class _SocketIOLogHandler(logging.Handler):
    """
    Forwards every log record to all connected /debug clients.

    Uses a thread-local re-entrancy guard to prevent infinite recursion
    if Socket.IO itself triggers a log call during emit().
    Zero overhead when _debug_clients == 0.
    """

    _in_emit: threading.local = threading.local()

    def emit(self, record: logging.LogRecord) -> None:
        if _debug_clients == 0:
            return
        if getattr(self._in_emit, "active", False):
            return
        self._in_emit.active = True
        try:
            ts = (
                datetime.fromtimestamp(record.created).strftime("%H:%M:%S")
                + f".{int(record.msecs):03d}"
            )
            socketio.emit(
                "log_entry",
                {
                    "level":   record.levelname,
                    "time":    ts,
                    "name":    record.name,
                    "message": record.getMessage(),
                },
                namespace="/debug",
            )
        except Exception:
            pass
        finally:
            self._in_emit.active = False


_debug_handler = _SocketIOLogHandler()
_debug_handler.setLevel(logging.DEBUG)
log.addHandler(_debug_handler)

# ── Room definitions ──────────────────────────────────────────────────────────
# These are the canonical sensor identifiers for the entire project.
# Each ESP32 unit MUST send exactly this string in the "sensor" field of every
# POST /update request.  The display name (value) is shown in the UI and reports.
#
#   ESP32 firmware → server POST body
#   { "sensor": "room1",  "mac": "...", "rssi": -65 }
#   { "sensor": "room2",  "mac": "...", "rssi": -70 }
#   { "sensor": "room3",  "mac": "...", "rssi": -75 }
ROOMS: dict[str, str] = {
    "room1": "Room 1",
    "room2": "Room 2",
    "room3": "Room 3",
}

# Per-room calibration offset added to scores (dBm).  Adjust to compensate
# for hardware placement differences between ESP32 units.
ROOM_CALIBRATION: dict[str, float] = {
    "room1": 0.0,
    "room2": 0.0,
    "room3": 0.0,
}

# ── Tuning constants ──────────────────────────────────────────────────────────
# Search order for known_devices.json.  The first file that exists AND contains
# at least one device entry is used.  This lets the system find the file whether
# it was created by registration-page.py (home dir) or placed manually in the
# project directory.
KNOWN_DEVICES_CANDIDATES: list[Path] = [
    Path(__file__).parent / "known_devices.json",   # project directory (priority)
    Path.home() / "known_devices.json",             # home dir (legacy / Linux Pi)
]
CACHE_REFRESH_INTERVAL = 30      # s   – how often the daemon re-reads the file

# Scheduler
EVAL_INTERVAL          = 0.20    # s   – how often the evaluation loop runs (200 ms)

# Signal
EMA_ALPHA              = 0.40    # EMA smoothing (higher = faster response, more noise)
ACTIVE_TIMEOUT         = 6.0     # s   – sensor is "fresh" if last packet < this old
HOLD_TIMEOUT           = 20.0    # s   – hold last room assignment after signal loss
RSSI_MIN               = -90     # dBm – discard weaker signals
RAW_HISTORY            = 20      # ring-buffer size per sensor (timestamps only used for fresh_count)

# Hysteresis
SWITCH_THRESHOLD       = 5       # dB  – min advantage to start tracking a candidate room
CONFIRMATION_DELAY     = 1.5     # s   – confirmation time at exactly SWITCH_THRESHOLD dB
MIN_CONFIRM_DELAY      = 0.5     # s   – floor on adaptive confirmation (even very strong signals wait)
MIN_SAMPLES_FOR_SWITCH = 2       # fresh samples from candidate room before any switch is allowed

# Post-switch stabilisation
SETTLE_PERIOD          = 2.0     # s   – settling window after a switch
SETTLE_BIAS            = 3       # dB  – extra threshold required during SETTLE_PERIOD

# ── Derived constants ─────────────────────────────────────────────────────────
# Adaptive delay formula: delay = CONFIRMATION_DELAY × exp(−k × (adv − SWITCH_THRESHOLD))
# k chosen so delay halves at (SWITCH_THRESHOLD + 5) dB.
_HALF_ADV  = SWITCH_THRESHOLD + 5   # 10 dB → delay = CONFIRMATION_DELAY / 2
_CONFIRM_K = math.log(2) / (_HALF_ADV - SWITCH_THRESHOLD)   # ≈ 0.1386


def _adaptive_delay(advantage: float) -> float:
    """
    Confirmation delay shrinks smoothly as signal advantage grows.

        adv =  5 dB  →  1.50 s
        adv = 10 dB  →  0.75 s
        adv = 13 dB  →  0.53 s
        adv ≥ 14 dB  →  0.50 s  (floor = MIN_CONFIRM_DELAY)
    """
    raw = CONFIRMATION_DELAY * math.exp(-_CONFIRM_K * (advantage - SWITCH_THRESHOLD))
    return max(MIN_CONFIRM_DELAY, raw)


# ── Known-devices cache ───────────────────────────────────────────────────────
_known_devices_cache: dict[str, dict] = {}
_cache_lock = threading.Lock()
_known_devices_source: Path = KNOWN_DEVICES_CANDIDATES[0]   # tracks which file is active


def _load_known_devices_from_file() -> dict[str, dict]:
    """
    Search KNOWN_DEVICES_CANDIDATES in order.  Use the first path that exists
    and contains at least one device entry.  Log every decision so the failure
    point is always visible in the console output.
    """
    global _known_devices_source

    log.info("DIAG ── known_devices search ──────────────────────────")
    for path in KNOWN_DEVICES_CANDIDATES:
        abs_path = path.resolve()
        exists   = path.exists()
        log.info("DIAG   candidate: %s  exists=%s", abs_path, exists)

        if not exists:
            continue

        try:
            with open(path, "r", encoding="utf-8") as f:
                raw_text = f.read().strip()

            log.info("DIAG   file size: %d bytes  content: %.120s", len(raw_text), raw_text)

            raw = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            log.error("DIAG   JSON parse FAILED for %s: %s", abs_path, exc)
            continue
        except Exception as exc:
            log.error("DIAG   could not open %s: %s", abs_path, exc)
            continue

        if not raw:
            log.info("DIAG   %s is valid JSON but EMPTY – skipping", abs_path)
            continue

        result = {str(k).upper().strip(): v for k, v in raw.items()}
        _known_devices_source = path
        log.info("DIAG   LOADED %d device(s) from %s", len(result), abs_path)
        for mac, info in result.items():
            log.info("DIAG     MAC=%-17s  name=%s", mac, info.get("name", "?"))
        log.info("DIAG ── end search ─────────────────────────────────")
        return result

    log.warning(
        "DIAG ── NO POPULATED known_devices.json FOUND ──────────────\n"
        "DIAG   Checked paths:\n%s\n"
        "DIAG   Either populate %s with device entries\n"
        "DIAG   or run registration-page.py to register devices.\n"
        "DIAG ────────────────────────────────────────────────────────",
        "\n".join(f"DIAG     {p.resolve()}" for p in KNOWN_DEVICES_CANDIDATES),
        KNOWN_DEVICES_CANDIDATES[0].resolve(),
    )
    return {}


def _cache_refresh_loop() -> None:
    """Daemon: keep known_devices.json in memory, refresh every 30 s."""
    global _known_devices_cache
    while True:
        loaded = _load_known_devices_from_file()
        with _cache_lock:
            _known_devices_cache = loaded
        log.info("DIAG cache refresh done – %d device(s) in memory", len(loaded))
        time.sleep(CACHE_REFRESH_INTERVAL)


def get_known_devices() -> dict[str, dict]:
    with _cache_lock:
        return dict(_known_devices_cache)


# ── Per-sensor state ──────────────────────────────────────────────────────────
class SensorData:
    """
    State for one (MAC, sensor/room) pair.

    EMA is updated O(1) per incoming packet.
    raw_deque stores only (timestamp, rssi) pairs for fresh_count().
    At evaluation time the EMA is read in O(1) — no iteration required.

    Why EMA instead of time_decayed_average?
      • time_decayed_average iterates the full deque at evaluation time.
      • EMA is maintained incrementally — cheaper and equivalent for low packet rates.
      • A spike at RSSI = −40 when EMA = −65 only shifts EMA to ≈ −55
        (with α=0.4), cutting the apparent advantage from 25 dB to 10 dB.
        Combined with MIN_SAMPLES_FOR_SWITCH, this blocks false positives.
    """

    __slots__ = ("ema", "last_packet_time", "raw_deque")

    def __init__(self) -> None:
        self.ema: Optional[float] = None
        self.last_packet_time: float = 0.0
        self.raw_deque: deque = deque(maxlen=RAW_HISTORY)

    def ingest(self, rssi: float, now: float) -> None:
        """Store sample and update EMA.  Called from the ingestion thread."""
        self.raw_deque.append((now, rssi))
        self.last_packet_time = now
        if self.ema is None:
            self.ema = float(rssi)          # cold start: EMA = first sample
        else:
            self.ema = EMA_ALPHA * rssi + (1.0 - EMA_ALPHA) * self.ema

    def fresh_count(self, now: float) -> int:
        """Number of packets received within ACTIVE_TIMEOUT."""
        return sum(1 for ts, _ in self.raw_deque if now - ts <= ACTIVE_TIMEOUT)

    def is_active(self, now: float) -> bool:
        """True if sensor has delivered at least one fresh packet."""
        return self.ema is not None and (now - self.last_packet_time) < ACTIVE_TIMEOUT


# ── Per-device state ──────────────────────────────────────────────────────────
class DeviceState:
    """
    All mutable state for one tracked MAC address.

    One threading.Lock per instance means two different MACs are processed
    fully concurrently.  Only _devices registry access (creation) needs the
    short global lock.
    """

    __slots__ = (
        "mac",
        "sensors",           # dict[sensor_key → SensorData]
        "current_room",      # str | None  – confirmed room assignment
        "last_seen",         # float       – wall time of latest accepted /update
        "last_switch_time",  # float       – wall time of latest confirmed switch
        "candidate_room",    # str | None  – room being evaluated for switch
        "candidate_since",   # float|None  – when candidate first cleared all gates
        "first_seen",        # float       – session start
        "session_last_seen", # float
        "last_update_time",  # float       – for duration accumulation
        "room_durations",    # dict[room_key → seconds]
        "movement_history",  # list[room_key]
        "switch_count",      # int
        "lock",              # threading.Lock  – per-device
    )

    def __init__(self, mac: str, now: float) -> None:
        self.mac              = mac
        self.sensors:          dict[str, SensorData]  = {}
        self.current_room:     Optional[str]           = None
        self.last_seen:        float                   = 0.0
        self.last_switch_time: float                   = 0.0
        self.candidate_room:   Optional[str]           = None
        self.candidate_since:  Optional[float]         = None
        self.first_seen:       float                   = now
        self.session_last_seen: float                  = now
        self.last_update_time: float                   = 0.0
        self.room_durations:   dict[str, float]        = {}
        self.movement_history: list[str]               = []
        self.switch_count:     int                     = 0
        self.lock              = threading.Lock()

    def get_sensor(self, sensor: str) -> SensorData:
        """Return (lazily creating) the SensorData for a given room sensor."""
        s = self.sensors.get(sensor)
        if s is None:
            s = SensorData()
            self.sensors[sensor] = s
        return s


# Global device registry
_devices: dict[str, DeviceState]   = {}
_devices_registry_lock             = threading.Lock()


def _get_or_create_device(mac: str, now: float) -> DeviceState:
    """
    Return existing DeviceState or create one atomically.
    Double-checked locking: avoids acquiring the registry lock on the hot path.
    """
    state = _devices.get(mac)
    if state is not None:
        return state
    new_state = DeviceState(mac, now)
    with _devices_registry_lock:
        return _devices.setdefault(mac, new_state)


# ── Room scoring (EMA-based) ──────────────────────────────────────────────────
def _compute_room_scores(state: DeviceState, now: float) -> dict[str, float]:
    """
    Build calibrated room scores from current EMA values.

    Only sensors with fresh data (last_packet_time < ACTIVE_TIMEOUT) contribute.
    Reading EMA is O(1) — no deque iteration.

    Caller must hold state.lock.
    """
    scores: dict[str, float] = {}
    for sensor, sdata in state.sensors.items():
        if sdata.is_active(now) and sdata.ema is not None:
            scores[sensor] = sdata.ema + ROOM_CALIBRATION.get(sensor, 0.0)
    return scores


# ── Room decision state machine ───────────────────────────────────────────────
def _fresh_count_for(state: DeviceState, room: str, now: float) -> int:
    """Fresh sample count from a specific sensor/room.  Caller holds state.lock."""
    sdata = state.sensors.get(room)
    return sdata.fresh_count(now) if sdata else 0


def _try_switch_room(
    state: DeviceState, now: float
) -> tuple[bool, dict[str, float]]:
    """
    Core state machine: evaluate room scores and apply hysteresis.

    Returns (changed: bool, scores: dict) so the caller can reuse scores
    in _build_device_info without re-computing them.

    Caller must hold state.lock.

    Gate ordering (each gate must pass before the next is evaluated):
      1. Scores exist for any sensor                     – basic signal presence
      2. A different room scores higher than current      – directional signal
      3. Advantage ≥ effective_threshold                  – meaningful difference
         (effective_threshold raised by SETTLE_BIAS for SETTLE_PERIOD after switch)
      4. Candidate sensor has ≥ MIN_SAMPLES_FOR_SWITCH   – spike immunity
      5. Candidate has been consistently better for       – confirmation time
         _adaptive_delay(advantage) seconds               (scales with strength)
    """
    scores = _compute_room_scores(state, now)
    if not scores:
        return False, scores

    sorted_rooms   = sorted(scores.items(), key=lambda x: x[1], reverse=True)
    measured_room, measured_rssi = sorted_rooms[0]
    prev_room      = state.current_room

    # ── Gate 0: first assignment ──────────────────────────────────────────────
    if prev_room is None:
        fc = _fresh_count_for(state, measured_room, now)
        if fc >= MIN_SAMPLES_FOR_SWITCH:
            _do_switch(state, measured_room, now)
            return True, scores
        # Not enough samples yet — start candidate timer early
        if state.candidate_room != measured_room:
            state.candidate_room  = measured_room
            state.candidate_since = now
        return False, scores

    # ── Already in the best room ──────────────────────────────────────────────
    if measured_room == prev_room:
        state.candidate_room  = None
        state.candidate_since = None
        return False, scores

    # ── Gate 1: sufficient RSSI advantage ────────────────────────────────────
    prev_rssi = scores.get(prev_room)

    if prev_rssi is None:
        # Current room has no fresh data — allow switch if enough samples
        fc = _fresh_count_for(state, measured_room, now)
        if fc >= MIN_SAMPLES_FOR_SWITCH:
            _do_switch(state, measured_room, now)
            return True, scores
        if state.candidate_room != measured_room:
            state.candidate_room  = measured_room
            state.candidate_since = now
        return False, scores

    advantage = measured_rssi - prev_rssi

    # Post-switch settling: raise threshold to prevent immediate flapping
    effective_threshold = SWITCH_THRESHOLD
    if state.last_switch_time > 0.0 and (now - state.last_switch_time) < SETTLE_PERIOD:
        effective_threshold += SETTLE_BIAS

    if advantage < effective_threshold:
        state.candidate_room  = None
        state.candidate_since = None
        return False, scores

    # ── Gate 2: minimum sample count (spike immunity) ─────────────────────────
    fc = _fresh_count_for(state, measured_room, now)
    if fc < MIN_SAMPLES_FOR_SWITCH:
        # Track candidate so timer starts, but do not switch yet
        if state.candidate_room != measured_room:
            state.candidate_room  = measured_room
            state.candidate_since = now
        return False, scores

    # ── Gate 3: adaptive confirmation time ────────────────────────────────────
    if state.candidate_room != measured_room:
        # First cycle where ALL gates passed: start the confirmation timer
        state.candidate_room  = measured_room
        state.candidate_since = now

    elapsed = now - (state.candidate_since or now)
    delay   = _adaptive_delay(advantage)

    if elapsed >= delay:
        _do_switch(state, measured_room, now)
        return True, scores

    return False, scores


def _do_switch(state: DeviceState, new_room: str, now: float) -> None:
    """
    Commit a confirmed room change. Updates all analytics state.
    Caller must hold state.lock.
    """
    prev_room = state.current_room

    if prev_room and prev_room != new_room:
        elapsed = now - (state.last_update_time or now)
        if elapsed > 0.0:
            state.room_durations[prev_room] = (
                state.room_durations.get(prev_room, 0.0) + elapsed
            )
        state.movement_history.append(new_room)
        state.switch_count += 1
        log.info(
            "SWITCH  %-17s  %s → %s  (#%d)",
            state.mac, prev_room, new_room, state.switch_count,
        )
    elif not prev_room:
        state.movement_history.append(new_room)
        log.info("FIRST   %-17s  → %s", state.mac, new_room)

    state.current_room     = new_room
    state.last_update_time = now
    state.last_switch_time = now
    state.candidate_room   = None
    state.candidate_since  = None


# ── Device info serialisation ─────────────────────────────────────────────────
def _build_device_info(
    state:  DeviceState,
    known:  dict,
    now:    float,
    scores: Optional[dict[str, float]] = None,
) -> Optional[dict]:
    """
    Build the JSON payload for one device.

    Accepts pre-computed scores to avoid a second _compute_room_scores call.
    Caller must hold state.lock.
    """
    if state.current_room is None:
        return None

    is_live = (now - state.last_seen) < ACTIVE_TIMEOUT
    if not is_live and (now - state.last_seen) >= HOLD_TIMEOUT:
        return None

    if scores is None:
        scores = _compute_room_scores(state, now)

    room_rssi = scores.get(state.current_room)

    if scores:
        sv         = sorted(scores.values(), reverse=True)
        confidence: Optional[float] = (sv[0] - sv[1]) if len(sv) > 1 else 999.0
    else:
        confidence = None

    return {
        "mac":              state.mac,
        "name":             known.get("name"),
        "current_room_key": state.current_room,
        "current_room":     ROOMS.get(state.current_room, state.current_room),
        "best_rssi":        round(room_rssi, 1) if room_rssi is not None else None,
        "confidence":       round(confidence, 1) if confidence is not None else None,
    }


def get_live_devices(known_devices: dict[str, dict]) -> list[dict]:
    """Full device list for GET /devices.  Acquires per-device locks individually."""
    now    = time.time()
    result = []
    for mac, state in list(_devices.items()):
        known = known_devices.get(mac)
        if not known:
            continue
        with state.lock:
            info = _build_device_info(state, known, now)
        if info:
            result.append(info)
    return result


# ── Centralized evaluation scheduler ─────────────────────────────────────────
def _run_evaluation_cycle(known: dict[str, dict], now: float) -> None:
    """
    Evaluate every active device in one consistent pass.

    Collects pending events (device_moved, device_left) into lists, then
    emits them all AFTER releasing all device locks.  This prevents holding
    a device lock during Socket.IO I/O.

    All devices share the same evaluation timestamp (now) so comparison
    between devices is temporally consistent.
    """
    moved: list[dict]                   = []
    left:  list[tuple[str, str]]        = []   # (mac, previous_room_key)

    log.info("EVAL cycle: %d device(s) in registry, %d known device(s)",
             len(_devices), len(known))

    for mac, state in list(_devices.items()):
        known_info = known.get(mac)

        with state.lock:
            # ── Hold-timeout expiry ───────────────────────────────────────────
            if (
                state.current_room is not None
                and state.last_seen > 0.0
                and (now - state.last_seen) >= HOLD_TIMEOUT
            ):
                old_room = state.current_room
                state.current_room    = None
                state.candidate_room  = None
                state.candidate_since = None
                left.append((mac, old_room))
                log.info("EXPIRED %-17s  (was in %s)", mac, old_room)
                continue

            # ── Skip devices not in known_devices ────────────────────────────
            if not known_info:
                continue

            # ── Skip devices with no signal ever ─────────────────────────────
            if state.last_seen == 0.0:
                continue

            # ── Room evaluation ───────────────────────────────────────────────
            changed, scores = _try_switch_room(state, now)
            if changed:
                info = _build_device_info(state, known_info, now, scores)
                if info:
                    moved.append(info)

    # ── Emit outside all locks ────────────────────────────────────────────────
    for info in moved:
        socketio.emit("device_moved", {"device": info})

    for mac, old_room in left:
        socketio.emit("device_left", {"mac": mac, "previous_room_key": old_room})


def _evaluation_loop() -> None:
    """
    Background daemon: calls _run_evaluation_cycle every EVAL_INTERVAL seconds.

    Uses a sleep-to-boundary pattern so evaluation time does not accumulate
    into the interval — the cycle stays at EVAL_INTERVAL regardless of how
    long the evaluation itself takes.
    """
    log.info(
        "Evaluation scheduler started  (interval: %.0f ms)",
        EVAL_INTERVAL * 1000,
    )
    while True:
        t_start  = time.monotonic()
        known    = get_known_devices()
        now      = time.time()
        _run_evaluation_cycle(known, now)
        elapsed  = time.monotonic() - t_start
        global _last_eval_ms
        _last_eval_ms = elapsed * 1000
        time.sleep(max(0.0, EVAL_INTERVAL - elapsed))


# ── Routes ────────────────────────────────────────────────────────────────────
@app.route("/")
def index():
    return render_template("index.html", rooms=ROOMS)


@app.route("/devices")
def devices():
    """Full device list – initial page load and 10 s reconciliation fallback."""
    return jsonify(get_live_devices(get_known_devices()))


@app.route("/update", methods=["POST"])
def update():
    """
    Pure ingestion endpoint: store the RSSI sample and update the EMA.

    No room evaluation.  No WebSocket emission.
    Returns in < 1 ms for known devices; the evaluation scheduler handles
    the rest on its own consistent 200 ms clock.

    Body: { "sensor": "room1", "mac": "AA:BB:CC:DD:EE:FF", "rssi": -65 }
    """
    data = request.get_json(force=True, silent=True)
    if data is None:
        log.warning("PKT  REJECT  body is not valid JSON")
        return jsonify({"error": "invalid JSON"}), 400

    sensor   = data.get("sensor")
    mac_raw  = data.get("mac", "")
    mac      = str(mac_raw).upper().strip()
    rssi_raw = data.get("rssi")

    log.info("PKT  IN   sensor=%-10s  mac_raw=%-17s  mac_norm=%-17s  rssi=%s",
             sensor, mac_raw, mac, rssi_raw)

    if not sensor or not mac or rssi_raw is None:
        log.warning("PKT  REJECT  missing field(s): sensor=%s mac=%s rssi=%s",
                    sensor, mac, rssi_raw)
        return jsonify({"error": "missing data"}), 400

    if sensor not in ROOMS:
        log.warning("PKT  REJECT  sensor='%s' not in ROOMS=%s", sensor, list(ROOMS.keys()))
        return jsonify({"error": f"unknown sensor '{sensor}'"}), 400

    rssi = int(rssi_raw)
    if rssi < RSSI_MIN:
        log.info("PKT  IGNORE  rssi=%d below RSSI_MIN=%d", rssi, RSSI_MIN)
        return jsonify({"ignored": True, "reason": "weak signal"})

    known = get_known_devices()
    if mac not in known:
        log.warning(
            "PKT  IGNORE  mac=%s not found in known_devices "
            "(%d loaded: %s)",
            mac, len(known),
            ", ".join(known.keys()) if known else "NONE – file is empty or missing",
        )
        return jsonify({"ignored": True, "reason": "unknown device"})

    log.info("PKT  ACCEPT  mac=%-17s  name=%-12s  sensor=%s  rssi=%d",
             mac, known[mac].get("name", "?"), sensor, rssi)

    now   = time.time()
    state = _get_or_create_device(mac, now)

    with state.lock:
        state.get_sensor(sensor).ingest(rssi, now)
        state.last_seen        = now
        state.session_last_seen = now
        if state.first_seen == 0.0:
            state.first_seen = now

    return jsonify({"ok": True})


# ── Debug page ────────────────────────────────────────────────────────────────
@app.route("/debug/known")
def debug_known():
    """
    Returns the full contents of the in-memory known-devices cache.
    Useful for verifying that known_devices.json was loaded correctly.
    Hit http://host:5000/debug/known in a browser to inspect.
    """
    known = get_known_devices()
    return jsonify({
        "source_file":    str(_known_devices_source.resolve()),
        "candidate_paths": [str(p.resolve()) for p in KNOWN_DEVICES_CANDIDATES],
        "device_count":   len(known),
        "devices": {
            mac: {
                "name": info.get("name"),
                "ip":   info.get("ip"),
            }
            for mac, info in known.items()
        },
    })


@app.route("/debug")
def debug_page():
    return render_template("debug.html", rooms=ROOMS, eval_interval_ms=int(EVAL_INTERVAL * 1000))


@app.route("/debug/state")
def debug_state():
    """
    Snapshot of all in-memory device state for the debug dashboard.
    Returns raw EMA values, fresh counts, candidate status, switch counts, etc.
    """
    now   = time.time()
    known = get_known_devices()

    devices_out: list[dict] = []
    for mac, state in sorted(_devices.items()):
        with state.lock:
            sensors_out: dict[str, dict] = {}
            for sensor, sdata in state.sensors.items():
                sensors_out[sensor] = {
                    "ema":             round(sdata.ema, 1) if sdata.ema is not None else None,
                    "last_packet_ago": round(now - sdata.last_packet_time, 2),
                    "fresh_count":     sdata.fresh_count(now),
                    "is_active":       sdata.is_active(now),
                }
            devices_out.append({
                "mac":               mac,
                "name":              (known.get(mac) or {}).get("name"),
                "current_room":      state.current_room,
                "switch_count":      state.switch_count,
                "last_seen_ago":     round(now - state.last_seen, 2)        if state.last_seen > 0.0        else None,
                "last_switch_ago":   round(now - state.last_switch_time, 1) if state.last_switch_time > 0.0 else None,
                "first_seen_ago":    round(now - state.first_seen, 0)       if state.first_seen > 0.0       else None,
                "candidate_room":    state.candidate_room,
                "candidate_since_ago": round(now - state.candidate_since, 2) if state.candidate_since else None,
                "sensors":           sensors_out,
            })

    return jsonify({
        "now":             round(now, 3),
        "eval_interval_ms": int(EVAL_INTERVAL * 1000),
        "last_eval_ms":    round(_last_eval_ms, 2),
        "known_count":     len(known),
        "tracked_count":   len(_devices),
        "active_count":    sum(1 for d in devices_out if d["current_room"] is not None),
        "devices":         devices_out,
    })


@socketio.on("connect", namespace="/debug")
def debug_connect():
    global _debug_clients
    with _debug_lock:
        _debug_clients += 1
    log.info("Debug client connected  (open tabs: %d)", _debug_clients)


@socketio.on("disconnect", namespace="/debug")
def debug_disconnect():
    global _debug_clients
    with _debug_lock:
        _debug_clients = max(0, _debug_clients - 1)
    log.info("Debug client disconnected  (open tabs: %d)", _debug_clients)


# ── Session report (shutdown) ─────────────────────────────────────────────────
def _fmt_time(ts: Optional[float]) -> str:
    if not ts:
        return "N/A"
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def _finalize_durations(now: float) -> None:
    for state in _devices.values():
        with state.lock:
            if state.current_room and state.last_update_time:
                elapsed = now - state.last_update_time
                if elapsed > 0.0:
                    state.room_durations[state.current_room] = (
                        state.room_durations.get(state.current_room, 0.0) + elapsed
                    )
                    state.last_update_time = now


def _build_report() -> list[dict]:
    now = time.time()
    _finalize_durations(now)
    known  = get_known_devices()
    report = []

    for mac, state in sorted(_devices.items()):
        if mac not in known:
            continue
        with state.lock:
            durations = dict(state.room_durations)
            history   = list(state.movement_history)
            sc        = state.switch_count
            fs        = state.first_seen
            ls        = state.session_last_seen

        pretty   = {ROOMS.get(r, r): round(s, 1) for r, s in durations.items()}
        best_key = max(durations, key=durations.get) if durations else None
        timeline = " → ".join(ROOMS.get(r, r) for r in history)

        report.append({
            "name":                 known[mac].get("name"),
            "mac":                  mac,
            "first_seen":           _fmt_time(fs),
            "last_seen":            _fmt_time(ls),
            "time_by_room_seconds": pretty,
            "most_of_time_in":      ROOMS.get(best_key, best_key) if best_key else None,
            "movement_timeline":    timeline,
            "room_switches":        sc,
        })
    return report


def save_report() -> None:
    report = _build_report()
    with open("session_report.txt", "w", encoding="utf-8") as f:
        f.write("Indoor Tracking Session Report\n")
        f.write("=" * 40 + "\n\n")
        if not report:
            f.write("No tracked devices in this session.\n")
        else:
            for item in report:
                f.write(f"Name: {item['name']}\n")
                f.write(f"MAC:  {item['mac']}\n")
                f.write(f"First seen: {item['first_seen']}\n")
                f.write(f"Last seen:  {item['last_seen']}\n")
                f.write("Time by room:\n")
                for room, secs in (item["time_by_room_seconds"] or {}).items():
                    f.write(f"  - {room}: {secs} s\n")
                f.write(f"Most of the time in: {item['most_of_time_in']}\n")
                f.write(f"Room switches: {item['room_switches']}\n")
                f.write(f"Movement: {item['movement_timeline']}\n")
                f.write("-" * 40 + "\n")
    with open("session_report.json", "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)
    log.info("Session report saved: session_report.txt / session_report.json")


# ── Entry point ───────────────────────────────────────────────────────────────
if __name__ == "__main__":
    log.info("=" * 60)
    log.info("  Active Tracking Server – startup diagnostics")
    log.info("=" * 60)

    # ── 1. Room configuration ──────────────────────────────────────────────────
    log.info("STARTUP rooms configured: %s", dict(ROOMS))
    log.info("STARTUP expected ESP32 sensor keys: %s", list(ROOMS.keys()))

    # ── 2. Warm the known-devices cache ────────────────────────────────────────
    with _cache_lock:
        _known_devices_cache = _load_known_devices_from_file()

    count = len(_known_devices_cache)
    if count == 0:
        log.warning(
            "STARTUP *** WARNING: 0 known devices loaded. "
            "No packets will be accepted until known_devices.json is populated. "
            "Add device entries then restart, or wait for the 30 s cache refresh. "
            "To register devices manually see known_devices.json format: "
            '{"AA:BB:CC:DD:EE:FF": {"name": "Alice"}}  '
            "Inspect live state at http://0.0.0.0:5000/debug/known"
        )
    else:
        log.info("STARTUP %d known device(s) loaded:", count)
        for mac, info in _known_devices_cache.items():
            log.info("STARTUP   %-17s  →  %s", mac, info.get("name", "?"))

    # ── 3. Start background threads ────────────────────────────────────────────
    threading.Thread(
        target=_cache_refresh_loop, daemon=True, name="cache-refresh"
    ).start()
    log.info("STARTUP cache-refresh thread started (interval %ds)", CACHE_REFRESH_INTERVAL)

    threading.Thread(
        target=_evaluation_loop, daemon=True, name="eval-scheduler"
    ).start()
    log.info("STARTUP eval-scheduler thread started (interval %.0fms)", EVAL_INTERVAL * 1000)

    log.info("=" * 60)
    log.info("  Dashboard → http://0.0.0.0:5000/")
    log.info("  Debug     → http://0.0.0.0:5000/debug")
    log.info("  Known dev → http://0.0.0.0:5000/debug/known")
    log.info("=" * 60)

    try:
        socketio.run(app, host="0.0.0.0", port=5000, debug=False)
    except KeyboardInterrupt:
        log.info("Shutting down…")
    finally:
        save_report()
