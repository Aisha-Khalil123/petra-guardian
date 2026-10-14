"""Decision rules for Petra Guardian.

Deliberately rule-based, not learned. Every escalation decision here can be
read, explained to a judge, and changed live. The model classifies; these
rules decide.
"""

import time, json, os

# ---------------------------------------------------------------- risk score

# Event weights. Class names match labels.json from the trained model.
WEIGHTS = {
    # driver vision (from the model)
    'phone_use':        5,
    'drinking':         3,
    'reaching_behind':  4,

    # telematics (simulated / replayed)
    'harsh_brake':      2,
    'rapid_accel':      2,
    'speeding':         3,

    # rider side
    'route_deviation':  4,
    'rider_concern':    4,
    'rider_threat':     8,

    # logged for the operator's timeline, never scored
    'area_entered':     0,
    'trip_started':     0,
    'sensor_rejected':  0,   # the system looked and decided it was nothing
    'sharp_corner':     2,
}

HALF_LIFE = 120.0    # seconds for an event's weight to halve
WINDOW    = 300.0    # ignore anything older than this

TIERS = [
    (8,   'nominal'),    # score < 8
    (15,  'elevated'),   # audio warning to the driver
    (25,  'high'),       # private rider check-in
    (1e9, 'critical'),   # safety team review
]


def risk_score(events, now=None):
    """Weighted sum of recent events, each decaying by half every HALF_LIFE."""
    now = now or time.time()
    total = 0.0
    for e in events:
        age = now - e['ts']
        if age > WINDOW or age < 0:
            continue
        w = WEIGHTS.get(e['type'], 0)
        if w:
            total += w * (0.5 ** (age / HALF_LIFE))
    return round(total, 1)


def tier(score):
    for limit, name in TIERS:
        if score < limit:
            return name
    return 'critical'


def load_config():
    """Everything a judge might ask to see or change, in one dict."""
    return {'weights': WEIGHTS, 'half_life': HALF_LIFE,
            'window': WINDOW, 'tiers': [t[0] for t in TIERS[:-1]]}


def apply_config(cfg):
    """Live-tune from the dashboard. Only known keys are accepted."""
    global HALF_LIFE
    for k, v in (cfg.get('weights') or {}).items():
        if k in WEIGHTS:
            WEIGHTS[k] = float(v)
    if 'half_life' in cfg:
        HALF_LIFE = float(cfg['half_life'])
    return load_config()


# -------------------------------------------------------------- debounce

DEBOUNCE_ON   = 6      # of the last 10 frames
DEBOUNCE_OFF  = 3      # hysteresis: clear below this
BUFFER_LEN    = 10
MIN_CONF      = 0.75   # chosen from the confidence histogram in training


def debounce(buf, on=DEBOUNCE_ON, min_conf=MIN_CONF):
    """Raise a state only when enough recent frames agree confidently.

    buf is a list of (class_name, confidence), oldest first.
    Returns the raised class name, or None.
    """
    if len(buf) < BUFFER_LEN:
        return None
    for cls in set(s for s, _ in buf):
        if cls == 'safe_driving':
            continue
        hits = sum(1 for s, c in buf if s == cls and c >= min_conf)
        if hits >= on:
            return cls
    return None


# ------------------------------------------------------ sensor thresholds
# A phone's accelerometer sees a pothole and a brake as the same spike. The
# difference is that braking changes your speed. So a reading only becomes an
# event once the GPS agrees with it. In production these readings come from
# the phone's IMU; here they are replayed.

SENSOR = {
    'harsh_brake':  {'a_fwd_max': -3.5, 'hold_s': 0.6, 'min_speed_drop': 2.0},
    'rapid_accel':  {'a_fwd_min':  3.0, 'hold_s': 1.0, 'min_speed_drop': 2.0},
    'sharp_corner': {'a_lat_min':  4.0, 'hold_s': 0.8},
    'speeding':     {'over_kmh':  15.0, 'hold_s': 10.0},
}


def check_sensor(kind, r):
    """Does this reading count? Returns (accepted, reason).

    reason explains a refusal in words an operator can read.
    """
    spec = SENSOR.get(kind)
    if not spec:
        return False, 'unknown sensor event'

    held = float(r.get('hold_s', spec.get('hold_s', 0)))
    if held < spec.get('hold_s', 0):
        return False, f'lasted {held}s, under {spec["hold_s"]}s'

    if kind in ('harsh_brake', 'rapid_accel'):
        a = float(r.get('a_fwd', 0))
        if kind == 'harsh_brake' and a > spec['a_fwd_max']:
            return False, f'{a} m/s2 is gentler than {spec["a_fwd_max"]}'
        if kind == 'rapid_accel' and a < spec['a_fwd_min']:
            return False, f'{a} m/s2 is gentler than {spec["a_fwd_min"]}'
        # the check that separates a pothole from a brake
        drop = abs(float(r.get('gps_delta', 0)))
        if drop < spec['min_speed_drop']:
            return False, f'speed changed {drop} m/s — the road moved, not the car'

    if kind == 'sharp_corner':
        if abs(float(r.get('a_lat', 0))) < spec['a_lat_min']:
            return False, f'{r.get("a_lat")} m/s2 lateral is under {spec["a_lat_min"]}'

    if kind == 'speeding':
        over = float(r.get('over_kmh', 0))
        if over < spec['over_kmh']:
            return False, f'{over} km/h over is under {spec["over_kmh"]}'

    return True, 'confirmed by GPS'


# --------------------------------------------------------- state machine

TRANSITIONS = {
    'monitoring':  ['elevated', 'sos_raised', 'closed'],
    'elevated':    ['monitoring', 'sos_raised', 'verifying'],
    'sos_raised':  ['verifying'],
    'verifying':   ['escalated', 'false_alarm'],
    'escalated':   ['dispatched', 'resolved'],
    'dispatched':  ['resolved'],
    'false_alarm': ['closed'],
    'resolved':    ['closed'],
    'closed':      [],
}


def can_move(frm, to):
    return to in TRANSITIONS.get(frm, [])


# ----------------------------------------------------------- dispatch gate

GATE_RULES = {
    'eta_advantage_s': 120,   # drone must beat the ambulance by this much
    'max_wind_ms':     12,
    'min_battery_pct': 45,
}


def evaluate_gate(ctx):
    """Pure function. Recommends; never launches.

    ctx keys: drone_eta_s, ambulance_eta_s, wind_ms, rain, battery_pct, in_nofly
    """
    checks = {
        'eta_advantage': (ctx.get('drone_eta_s', 1e9)
                          + GATE_RULES['eta_advantage_s']
                          < ctx.get('ambulance_eta_s', 0)),
        'weather':       (ctx.get('wind_ms', 99) < GATE_RULES['max_wind_ms']
                          and not ctx.get('rain', True)),
        'battery':       ctx.get('battery_pct', 0) > GATE_RULES['min_battery_pct'],
        'geofence':      not ctx.get('in_nofly', True),
    }
    failed = [k for k, ok in checks.items() if not ok]
    return {
        'checks': checks,
        'failed': failed,
        'approved': not failed,
        'requires_human_confirm': True,   # hardcoded. never computed.
        'ctx': ctx,
    }
