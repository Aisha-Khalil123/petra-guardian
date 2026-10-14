"""SQLite storage for Petra Guardian.

One append-only events table plus two small state tables.
Everything the operator sees is derived from events.
"""

import sqlite3, json, time, os

DB_PATH = os.getenv('PG_DB', 'guardian.db')

conn = sqlite3.connect(DB_PATH, check_same_thread=False)
conn.row_factory = sqlite3.Row

conn.executescript('''
CREATE TABLE IF NOT EXISTS trips (
    id          TEXT PRIMARY KEY,
    driver      TEXT,
    rider       TEXT,
    state       TEXT    DEFAULT 'monitoring',
    risk_score  REAL    DEFAULT 0,
    tier        TEXT    DEFAULT 'nominal',
    started_at  REAL,
    ended_at    REAL
);

CREATE TABLE IF NOT EXISTS events (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    trip_id  TEXT NOT NULL,
    ts       REAL NOT NULL,
    source   TEXT NOT NULL,
    type     TEXT NOT NULL,
    payload  TEXT NOT NULL DEFAULT '{}',
    lat      REAL,
    lon      REAL
);
CREATE INDEX IF NOT EXISTS idx_events_trip ON events (trip_id, ts);

CREATE TABLE IF NOT EXISTS incidents (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    trip_id    TEXT NOT NULL,
    opened_at  REAL,
    closed_at  REAL,
    outcome    TEXT,
    gate_result TEXT
);

-- Area guide messages, cached per area and language. Written once by the
-- Claude agent, reused by every later trip through the same district.
CREATE TABLE IF NOT EXISTS areas (
    name         TEXT NOT NULL,
    language     TEXT NOT NULL,
    lat          REAL,
    lng          REAL,
    general_info TEXT,
    source_url   TEXT,
    nearby       TEXT,
    message      TEXT NOT NULL,
    updated      REAL,
    PRIMARY KEY (name, language)
);

-- Every network response, keyed by what was asked. Pre-warm this and the
-- demo runs with no internet.
CREATE TABLE IF NOT EXISTS api_cache (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    ts    REAL
);

CREATE TABLE IF NOT EXISTS drivers (
    id        TEXT PRIMARY KEY,
    name      TEXT NOT NULL,
    phone     TEXT,
    vehicle   TEXT,
    plate     TEXT,
    status    TEXT DEFAULT 'active',
    joined_at REAL
);
''')

# trips gained route columns after Part 2; add them if this is an older file
_cols = {r['name'] for r in conn.execute('PRAGMA table_info(trips)')}
for col, decl in [('route_polyline', 'TEXT'), ('pickup_address', 'TEXT'),
                  ('dropoff_address', 'TEXT'), ('dropoff_lat', 'REAL'),
                  ('dropoff_lng', 'REAL'), ('last_area', 'TEXT'),
                  ('off_route_since', 'REAL'), ('deviation_reported', 'INTEGER'),
                  ('driver_id', 'TEXT'), ('off_route_ticks', 'INTEGER')]:
    if col not in _cols:
        conn.execute(f'ALTER TABLE trips ADD COLUMN {col} {decl}')

conn.commit()


# ---------- trips ----------

def create_trip(trip_id, driver='Ahmad K.', rider='Guest', driver_id='d-ahmad'):
    conn.execute(
        'INSERT OR REPLACE INTO trips '
        '(id, driver, rider, driver_id, state, started_at) VALUES (?,?,?,?,?,?)',
        (trip_id, driver, rider, driver_id, 'monitoring', time.time()))
    conn.commit()
    return get_trip(trip_id)


def get_trip(trip_id):
    row = conn.execute('SELECT * FROM trips WHERE id=?', (trip_id,)).fetchone()
    return dict(row) if row else None


def list_trips(active_only=True):
    q = 'SELECT * FROM trips'
    if active_only:
        q += ' WHERE ended_at IS NULL'
    q += ' ORDER BY risk_score DESC, started_at DESC'
    return [dict(r) for r in conn.execute(q).fetchall()]


def update_trip(trip_id, **fields):
    if not fields:
        return
    sets = ', '.join(f'{k}=?' for k in fields)
    conn.execute(f'UPDATE trips SET {sets} WHERE id=?',
                 (*fields.values(), trip_id))
    conn.commit()


# ---------- events ----------

def add_event(trip_id, source, etype, payload=None, lat=None, lon=None, ts=None):
    ts = ts or time.time()
    cur = conn.execute(
        'INSERT INTO events (trip_id, ts, source, type, payload, lat, lon) '
        'VALUES (?,?,?,?,?,?,?)',
        (trip_id, ts, source, etype, json.dumps(payload or {}), lat, lon))
    conn.commit()
    return {'id': cur.lastrowid, 'trip_id': trip_id, 'ts': ts,
            'source': source, 'type': etype, 'payload': payload or {},
            'lat': lat, 'lon': lon}


def recent_events(trip_id, window=300):
    cutoff = time.time() - window
    rows = conn.execute(
        'SELECT ts, type FROM events WHERE trip_id=? AND ts>=?',
        (trip_id, cutoff)).fetchall()
    return [{'ts': r['ts'], 'type': r['type']} for r in rows]


def trip_events(trip_id, limit=200):
    rows = conn.execute(
        'SELECT * FROM events WHERE trip_id=? ORDER BY ts DESC LIMIT ?',
        (trip_id, limit)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d['payload'] = json.loads(d['payload'])
        out.append(d)
    return out


# ---------- incidents ----------

def open_incident(trip_id):
    row = conn.execute(
        'SELECT id FROM incidents WHERE trip_id=? AND closed_at IS NULL',
        (trip_id,)).fetchone()
    if row:
        return row['id']
    cur = conn.execute(
        'INSERT INTO incidents (trip_id, opened_at) VALUES (?,?)',
        (trip_id, time.time()))
    conn.commit()
    return cur.lastrowid


def close_incident(trip_id, outcome):
    conn.execute(
        'UPDATE incidents SET closed_at=?, outcome=? '
        'WHERE trip_id=? AND closed_at IS NULL',
        (time.time(), outcome, trip_id))
    conn.commit()


def save_gate_result(trip_id, result):
    conn.execute(
        'UPDATE incidents SET gate_result=? WHERE trip_id=? AND closed_at IS NULL',
        (json.dumps(result), trip_id))
    conn.commit()


def clear_trip(trip_id):
    """Forget one trip entirely, leaving every other trip alone.

    Used when a scenario is replayed again, so a second run does not read
    as a continuation of the first.
    """
    conn.execute('DELETE FROM events WHERE trip_id=?', (trip_id,))
    conn.execute('DELETE FROM incidents WHERE trip_id=?', (trip_id,))
    conn.execute('DELETE FROM trips WHERE id=?', (trip_id,))
    conn.commit()


def area_seen(trip_id, area_name):
    """Routes zig-zag across district borders — don't re-announce an area."""
    row = conn.execute(
        "SELECT 1 FROM events WHERE trip_id=? AND type='area_entered' "
        "AND json_extract(payload,'$.area')=? LIMIT 1",
        (trip_id, area_name)).fetchone()
    return row is not None


def reset(keep_cache=True):
    """Wipe trip data before a demo run.

    The API and area caches survive by default — they are what let a
    rehearsed route run without a network.
    """
    conn.executescript(
        'DELETE FROM events; DELETE FROM trips; DELETE FROM incidents;')
    if not keep_cache:
        conn.executescript('DELETE FROM areas; DELETE FROM api_cache;')
    conn.commit()

def upsert_driver(did, name, phone=None, vehicle=None, plate=None,
                  status='active', joined_at=None):
    conn.execute(
        'INSERT OR REPLACE INTO drivers '
        '(id, name, phone, vehicle, plate, status, joined_at) VALUES (?,?,?,?,?,?,?)',
        (did, name, phone, vehicle, plate, status, joined_at or time.time()))
    conn.commit()


def get_driver(did):
    row = conn.execute('SELECT * FROM drivers WHERE id=?', (did,)).fetchone()
    return dict(row) if row else None


def list_drivers():
    return [dict(r) for r in
            conn.execute('SELECT * FROM drivers ORDER BY name').fetchall()]


def driver_trips(did, limit=20):
    rows = conn.execute(
        'SELECT id, started_at, ended_at, risk_score, tier, state FROM trips '
        'WHERE driver_id=? ORDER BY started_at DESC LIMIT ?',
        (did, limit)).fetchall()
    return [dict(r) for r in rows]
