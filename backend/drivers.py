"""Driver records and the long-window driver rating.

A trip's risk score halves every two minutes. That is right for deciding
whether to interrupt a ride happening now, and wrong for judging a person:
by that rule a driver who uses his phone on every single trip looks clean
the moment each trip ends.

So a driver rating does the opposite. No decay, a thirty-day window, and
normalised per trip — otherwise whoever works the most shifts always looks
like the worst driver. Same event stream as the live score, different
question asked of it.
"""

import time

import db
import rules

WINDOW_DAYS = 30
WINDOW_S = WINDOW_DAYS * 86400

# Events that say something about how a person drives. area_entered,
# trip_started, checkin_requested and the rest are timeline furniture.
RATED = ('phone_use', 'drinking', 'reaching_behind',
         'harsh_brake', 'rapid_accel', 'sharp_corner', 'speeding',
         'route_deviation')

# Weighted rated events per trip. Chosen so that one phone_use every other
# trip lands in 'watch', not 'good'.
BANDS = [(1.5, 'good'), (4.0, 'watch'), (8.0, 'coach'), (1e9, 'review')]


def band(per_trip):
    for limit, name in BANDS:
        if per_trip < limit:
            return name
    return 'review'


# ------------------------------------------------------------------ rating

def _counts(driver_id, cutoff):
    rows = db.conn.execute(
        'SELECT e.type AS type, COUNT(*) AS n '
        '  FROM events e JOIN trips t ON t.id = e.trip_id '
        ' WHERE t.driver_id = ? AND e.ts >= ? '
        ' GROUP BY e.type', (driver_id, cutoff)).fetchall()
    return {r['type']: r['n'] for r in rows if r['type'] in RATED}


def _trip_count(driver_id, cutoff):
    row = db.conn.execute(
        'SELECT COUNT(*) AS n FROM trips '
        ' WHERE driver_id = ? AND started_at >= ?',
        (driver_id, cutoff)).fetchone()
    return row['n'] if row else 0


def _trips_with(driver_id, cutoff, types):
    """How many distinct trips carried at least one of these event types.

    This is the number an operator can act on. "Phone use in 11 of his 34
    trips" starts a conversation; "6.2 out of 10" does not.
    """
    if not types:
        return 0
    marks = ','.join('?' * len(types))
    row = db.conn.execute(
        f'SELECT COUNT(DISTINCT e.trip_id) AS n '
        f'  FROM events e JOIN trips t ON t.id = e.trip_id '
        f' WHERE t.driver_id = ? AND e.ts >= ? AND e.type IN ({marks})',
        (driver_id, cutoff, *types)).fetchone()
    return row['n'] if row else 0


def rating(driver_id, now=None):
    now = now or time.time()
    cutoff = now - WINDOW_S

    trips = _trip_count(driver_id, cutoff)
    if not trips:
        return {'driver_id': driver_id, 'trips': 0, 'per_trip': 0.0,
                'band': 'unrated', 'counts': {}, 'flagged_trips': 0,
                'per_type': {}, 'window_days': WINDOW_DAYS}

    counts = _counts(driver_id, cutoff)
    weighted = sum(rules.WEIGHTS.get(k, 0) * n for k, n in counts.items())
    per_trip = weighted / trips

    return {
        'driver_id': driver_id,
        'trips': trips,
        'per_trip': round(per_trip, 2),
        'band': band(per_trip),
        'counts': counts,
        'flagged_trips': _trips_with(driver_id, cutoff, RATED),
        'per_type': {k: _trips_with(driver_id, cutoff, (k,)) for k in counts},
        'window_days': WINDOW_DAYS,
    }


def roster():
    """Every driver with their rating, worst first."""
    out = []
    for d in db.list_drivers():
        r = rating(d['id'])
        r.update({'name': d['name'], 'vehicle': d['vehicle'],
                  'plate': d['plate'], 'status': d['status']})
        out.append(r)
    out.sort(key=lambda x: (-x['per_trip'], x['name']))
    return out


def detail(driver_id):
    d = db.get_driver(driver_id)
    if not d:
        return None
    out = rating(driver_id)
    out.update(d)
    out['recent_trips'] = db.driver_trips(driver_id, limit=20)
    return out


# -------------------------------------------------------------- demo seed
# Five drivers with thirty days of history, so the roster is not empty at a
# demo. Clearly separate from anything the live system produced: every seeded
# trip id starts with 'seed-', and POST /drivers/seed is the only way in.

DEMO = [
    ('d-ahmad',  'Ahmad K.',  'Hyundai Accent',  '12-3456'),
    ('d-rania',  'Rania S.',  'Kia Rio',         '24-7781'),
    ('d-omar',   'Omar H.',   'Toyota Corolla',  '31-9034'),
    ('d-yousef', 'Yousef A.', 'Hyundai Elantra', '45-2210'),
    ('d-laila',  'Laila M.',  'Kia Cerato',      '58-6613'),
]

# driver -> (trips in the window, rated events spread across them)
HISTORY = {
    'd-ahmad':  (34, {'phone_use': 11, 'harsh_brake': 6, 'speeding': 3}),
    'd-rania':  (28, {'harsh_brake': 2}),
    'd-omar':   (41, {'harsh_brake': 9, 'sharp_corner': 7, 'rapid_accel': 5,
                      'speeding': 6, 'phone_use': 2}),
    'd-yousef': (19, {}),
    'd-laila':  (23, {'drinking': 4, 'harsh_brake': 3, 'route_deviation': 1}),
}


def seed():
    """Create the demo roster and its history. Idempotent."""
    import random
    rng = random.Random(7)          # same roster every run
    now = time.time()
    made = 0

    db.conn.execute("DELETE FROM events WHERE trip_id LIKE 'seed-%'")
    db.conn.execute("DELETE FROM trips  WHERE id      LIKE 'seed-%'")

    for did, name, vehicle, plate in DEMO:
        db.upsert_driver(did, name, vehicle=vehicle, plate=plate,
                         joined_at=now - rng.randint(120, 900) * 86400)
        trips, events = HISTORY[did]

        ids = []
        for n in range(trips):
            tid = f'seed-{did}-{n}'
            started = now - rng.uniform(0.5, WINDOW_DAYS - 0.5) * 86400
            db.conn.execute(
                'INSERT OR REPLACE INTO trips '
                '(id, driver, rider, driver_id, state, started_at, ended_at) '
                'VALUES (?,?,?,?,?,?,?)',
                (tid, name, 'Guest', did, 'closed', started, started + 1200))
            ids.append((tid, started))
            made += 1

        for etype, count in events.items():
            for _ in range(count):
                tid, started = rng.choice(ids)
                db.add_event(tid, 'driver_vision', etype,
                             {'seeded': True}, ts=started + rng.uniform(60, 900))

    db.conn.commit()
    return {'drivers': len(DEMO), 'trips': made}
