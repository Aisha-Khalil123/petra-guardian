"""Petra Guardian backend.

Run:  uvicorn main:app --reload --host 0.0.0.0 --port 8000
Docs: http://localhost:8000/docs
"""

# Load backend/.env before anything reads a key from the environment.
# rider.py picks up GOOGLE_MAPS_API_KEY, ANTHROPIC_API_KEY and WIKI_CONTACT
# at import time, so this has to run first.
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass                      # pip install python-dotenv

import os, json, time, base64, asyncio
from typing import Optional

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import db
import rules

app = FastAPI(title='Petra Guardian')

app.add_middleware(
    CORSMiddleware,
    allow_origins=['*'],          # demo only
    allow_methods=['*'],
    allow_headers=['*'],
)


# ------------------------------------------------------------ model (lazy)
# Part 3 drops model.keras next to this file. Until then the frame endpoint
# reports that no model is loaded instead of crashing at import time.

MODEL = None
LABELS = []

def load_model():
    global MODEL, LABELS
    if MODEL is not None:
        return True
    path = os.getenv('PG_MODEL', 'model.keras')
    if not os.path.exists(path):
        return False
    import tensorflow as tf                      # noqa: heavy, load on demand
    MODEL = tf.keras.models.load_model(path)
    LABELS = json.load(open('labels.json'))
    print(f'model loaded: {path} -> {LABELS}')
    return True


# --------------------------------------------------------- websocket hub

class Hub:
    """One dict replaces a message broker. Single process, single event loop."""

    def __init__(self):
        self.rooms = {'dashboard': [], 'driver': [], 'rider': []}

    async def join(self, role, ws):
        await ws.accept()
        self.rooms.setdefault(role, []).append(ws)

    def leave(self, role, ws):
        if ws in self.rooms.get(role, []):
            self.rooms[role].remove(ws)

    async def send(self, role, msg):
        dead = []
        for ws in list(self.rooms.get(role, [])):
            try:
                await ws.send_json(msg)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.leave(role, ws)

    async def broadcast(self, msg, roles=('dashboard',)):
        for r in roles:
            await self.send(r, msg)


hub = Hub()


# ------------------------------------------------------------- core write

async def record(trip_id, source, etype, payload=None, lat=None, lon=None):
    """The single funnel every signal passes through.

    Writes the event, recomputes the trip's risk score, pushes to the
    dashboard, and warns the driver if the tier calls for it.
    """
    ev = db.add_event(trip_id, source, etype, payload, lat, lon)

    score = rules.risk_score(db.recent_events(trip_id))
    t = rules.tier(score)
    db.update_trip(trip_id, risk_score=score, tier=t)

    # Sustained risk raises the incident by itself. Without this a trip would
    # sit in 'monitoring' however high the score went, and the only move the
    # state machine would offer an operator is to close it.
    trip = db.get_trip(trip_id)
    if (trip and trip['state'] == 'monitoring'
            and t in ('elevated', 'high', 'critical')
            and etype != 'state_change'):
        db.update_trip(trip_id, state='elevated')
        db.add_event(trip_id, 'system', 'state_change',
                     {'from': 'monitoring', 'to': 'elevated',
                      'note': f'risk reached {t}'})
        await hub.broadcast({'kind': 'event', 'trip_id': trip_id,
                             'type': 'state_change', 'source': 'system',
                             'payload': {'from': 'monitoring', 'to': 'elevated'},
                             'score': score, 'tier': t, 'ts': time.time()},
                            roles=('dashboard',))

    msg = {'kind': 'event', 'trip_id': trip_id, 'type': etype,
           'source': source, 'payload': payload or {},
           'score': score, 'tier': t, 'ts': ev['ts']}

    await hub.broadcast(msg, roles=('dashboard',))

    if t in ('elevated', 'high', 'critical'):
        await hub.send('driver', {'kind': 'warn', 'tier': t, 'score': score})
    if t in ('high', 'critical'):
        await hub.send('rider', {'kind': 'checkin', 'tier': t})

    return msg


# ----------------------------------------------------------------- models

class TripIn(BaseModel):
    trip_id: str
    driver: str = 'Ahmad K.'
    rider: str = 'Guest'

class EventIn(BaseModel):
    source: str = 'system'
    type: str
    payload: dict = {}
    lat: Optional[float] = None
    lon: Optional[float] = None

class StateIn(BaseModel):
    to: str
    by: str = 'operator'
    note: str = ''

class FrameIn(BaseModel):
    image: str            # data:image/jpeg;base64,...

class GateIn(BaseModel):
    drone_eta_s: float = 240
    ambulance_eta_s: float = 900
    wind_ms: float = 6
    rain: bool = False
    battery_pct: float = 82
    in_nofly: bool = False


# ------------------------------------------------------------- endpoints

@app.on_event('startup')
async def startup():
    """Import TensorFlow and load the model now, not on the first frame.

    The import takes 10-30s. Doing it lazily would stall the first camera
    frame and make the demo look broken.
    """
    loop = asyncio.get_event_loop()
    ok = await loop.run_in_executor(None, load_model)
    print('model ready' if ok else 'no model.keras yet — /frame will return 503')


@app.get('/health')
def health():
    return {'ok': True, 'model_loaded': MODEL is not None, 'ts': time.time()}


@app.post('/trips')
async def new_trip(t: TripIn):
    trip = db.create_trip(t.trip_id, t.driver, t.rider)
    FRAME_BUF.pop(t.trip_id, None)
    await hub.broadcast({'kind': 'trip_started', 'trip': trip})
    return trip


@app.get('/trips')
def trips(active_only: bool = True):
    return db.list_trips(active_only)


@app.get('/trips/{trip_id}')
def trip(trip_id: str):
    t = db.get_trip(trip_id)
    if not t:
        raise HTTPException(404, 'no such trip')
    return t


@app.get('/trips/{trip_id}/events')
def events(trip_id: str, limit: int = 200):
    return db.trip_events(trip_id, limit)


@app.post('/event/{trip_id}')
async def event(trip_id: str, e: EventIn):
    if not db.get_trip(trip_id):
        db.create_trip(trip_id)
    return await record(trip_id, e.source, e.type, e.payload, e.lat, e.lon)


# ---- frame classification (used from Part 3 onward) ----

FRAME_BUF: dict = {}          # trip_id -> [(class, conf), ...] last 10


@app.post('/frame/{trip_id}')
async def frame(trip_id: str, f: FrameIn):
    if not load_model():
        raise HTTPException(503, 'no model.keras on the server yet')

    import numpy as np, cv2
    raw = base64.b64decode(f.image.split(',')[-1])
    img = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise HTTPException(400, 'bad image')
    img = cv2.cvtColor(cv2.resize(img, (224, 224)), cv2.COLOR_BGR2RGB)

    probs = MODEL.predict(img[None].astype('float32'), verbose=0)[0]
    cls, conf = LABELS[int(probs.argmax())], float(probs.max())

    buf = FRAME_BUF.setdefault(trip_id, [])
    buf.append((cls, conf))
    if len(buf) > rules.BUFFER_LEN:
        buf.pop(0)

    raised = rules.debounce(buf)
    if raised and raised in rules.WEIGHTS:
        last = FRAME_BUF.get(trip_id + ':last')
        # one event per continuous episode, not one per frame
        if last != raised:
            FRAME_BUF[trip_id + ':last'] = raised
            await record(trip_id, 'driver_vision', raised, {'confidence': conf})
    elif not raised:
        FRAME_BUF.pop(trip_id + ':last', None)

    return {'state': cls, 'confidence': round(conf, 3), 'raised': raised}


# ---- state machine ----

@app.post('/trips/{trip_id}/state')
async def move_state(trip_id: str, s: StateIn):
    t = db.get_trip(trip_id)
    if not t:
        raise HTTPException(404, 'no such trip')

    if not rules.can_move(t['state'], s.to):
        await record(trip_id, 'system', 'illegal_transition',
                     {'from': t['state'], 'to': s.to})
        raise HTTPException(
            409, f"illegal transition {t['state']} -> {s.to}")

    db.update_trip(trip_id, state=s.to)
    if s.to in ('sos_raised', 'verifying'):
        db.open_incident(trip_id)
    if s.to in ('resolved', 'false_alarm', 'closed'):
        db.close_incident(trip_id, s.to)

    await record(trip_id, s.by, 'state_change',
                 {'from': t['state'], 'to': s.to, 'note': s.note})
    return db.get_trip(trip_id)


# ---- dispatch gate ----

@app.post('/gate/{trip_id}')
async def gate(trip_id: str, g: GateIn):
    result = rules.evaluate_gate(g.model_dump())
    db.save_gate_result(trip_id, result)
    await record(trip_id, 'system', 'gate_evaluated',
                 {'approved': result['approved'], 'failed': result['failed']})
    await hub.broadcast({'kind': 'gate', 'trip_id': trip_id, 'result': result})
    return result


@app.post('/gate/{trip_id}/confirm')
async def gate_confirm(trip_id: str, by: str = 'operator'):
    t = db.get_trip(trip_id)
    if not t or t['state'] != 'escalated':
        raise HTTPException(409, 'trip must be escalated before dispatch')
    db.update_trip(trip_id, state='dispatched')
    await record(trip_id, by, 'drone_dispatched', {'simulated': True})
    return db.get_trip(trip_id)


# ---- config ----

class SensorIn(BaseModel):
    """One raw reading from the phone's motion sensors and GPS.

    In production an SDK on the driver's phone posts these. Here they are
    replayed from a scenario file — the reading is scripted, the judgement
    that follows is not.
    """
    type: str
    a_fwd: float = 0.0
    a_lat: float = 0.0
    gps_delta: float = 0.0      # m/s of speed actually lost or gained
    over_kmh: float = 0.0
    hold_s: float = 0.0
    lat: Optional[float] = None
    lon: Optional[float] = None


@app.post('/telematics/{trip_id}')
async def telematics(trip_id: str, s: SensorIn):
    """A spike is not an event until the GPS agrees with it.

    A pothole and a brake look identical to an accelerometer. Only braking
    changes your speed, so a reading that moved the car gets scored and one
    that did not is logged as considered and dismissed.
    """
    if not db.get_trip(trip_id):
        db.create_trip(trip_id)

    reading = s.model_dump()
    accepted, reason = rules.check_sensor(s.type, reading)

    if accepted:
        await record(trip_id, 'driver_telematics', s.type,
                     {k: v for k, v in reading.items()
                      if k not in ('lat', 'lon') and v},
                     s.lat, s.lon)
    else:
        await record(trip_id, 'driver_telematics', 'sensor_rejected',
                     {'reading': s.type, 'why': reason}, s.lat, s.lon)

    return {'accepted': accepted, 'reason': reason, 'reading': s.type}


@app.post('/trips/{trip_id}/clear')
async def clear_trip(trip_id: str):
    """Forget one trip, so replaying a scenario starts from nothing."""
    db.clear_trip(trip_id)
    FRAME_BUF.pop(trip_id, None)
    await hub.broadcast({'kind': 'reset'})
    return {'ok': True, 'cleared': trip_id}


@app.post('/trips/{trip_id}/checkin')
async def checkin(trip_id: str, by: str = 'operator'):
    """Quietly ask the rider whether they are alright."""
    if not db.get_trip(trip_id):
        raise HTTPException(404, 'no such trip')
    await hub.send('rider', {'kind': 'checkin', 'trip_id': trip_id,
                             'tier': 'operator'})
    await record(trip_id, by, 'checkin_requested', {})
    return {'ok': True}


@app.get('/transitions')
def transitions():
    """The dashboard greys out moves the state machine would refuse."""
    return rules.TRANSITIONS


@app.get('/config')
def get_config():
    return rules.load_config()


@app.post('/config')
def set_config(cfg: dict):
    return rules.apply_config(cfg)


# ------------------------------------------------------- rider endpoints

import rider

PRESETS = json.load(open(os.path.join(os.path.dirname(__file__), 'routes.json'))) \
    if os.path.exists(os.path.join(os.path.dirname(__file__), 'routes.json')) else []

_http: Optional[object] = None

def http():
    global _http
    if _http is None:
        import httpx
        # follow_redirects matters: Wikipedia's summary API 301s to the
        # canonical title, and without this every article lookup fails.
        _http = httpx.AsyncClient(timeout=30, follow_redirects=True)
    return _http


class StartIn(BaseModel):
    preset: Optional[str] = None
    pickup: Optional[dict] = None       # {lat, lng, address}
    dropoff: Optional[dict] = None


class TickIn(BaseModel):
    lat: float
    lng: float
    final: bool = False
    lang: str = 'en'


class AskIn(BaseModel):
    lang: str = 'en'
    messages: list
    position: Optional[dict] = None
    previous: Optional[dict] = None


@app.get('/presets')
def presets():
    return PRESETS


@app.get('/places/search')
async def places_search(q: str, session: str = ''):
    if len(q.strip()) < 2:
        return []
    try:
        return await rider.autocomplete(http(), q.strip(), session)
    except RuntimeError as e:
        raise HTTPException(502, str(e))


@app.get('/places/resolve')
async def places_resolve(place_id: str, session: str = ''):
    try:
        return await rider.place_details(http(), place_id, session or None)
    except RuntimeError as e:
        raise HTTPException(502, str(e))


@app.get('/mapkey')
def mapkey():
    """The Maps JavaScript key. It is visible to the browser by design —
    restrict it by HTTP referrer in the Google console, not by secrecy."""
    return {'key': os.getenv('GOOGLE_MAPS_BROWSER_KEY')
                   or os.getenv('GOOGLE_MAPS_API_KEY', '')}


@app.post('/trip/{trip_id}/start')
async def trip_start(trip_id: str, s: StartIn):
    pickup, dropoff = s.pickup, s.dropoff
    if s.preset:
        p = next((x for x in PRESETS if x['id'] == s.preset), None)
        if not p:
            raise HTTPException(404, 'no such preset route')
        pickup, dropoff = p['pickup'], p['dropoff']
    if not pickup or not dropoff:
        raise HTTPException(400, 'give a preset, or a pickup and dropoff')

    try:
        route = await rider.compute_route(http(), pickup, dropoff)
    except RuntimeError as e:
        raise HTTPException(502, str(e))

    db.create_trip(trip_id)
    db.update_trip(trip_id,
                   route_polyline=route['polyline'],
                   pickup_address=pickup.get('address'),
                   dropoff_address=dropoff.get('address'),
                   dropoff_lat=dropoff['lat'], dropoff_lng=dropoff['lng'])
    FRAME_BUF.pop(trip_id, None)

    await record(trip_id, 'rider_app', 'trip_started',
                 {'from': pickup.get('address'), 'to': dropoff.get('address')})

    started = db.get_trip(trip_id)
    return {'tripId': trip_id,
            'driver': started['driver'],
            'driverId': started['driver_id'],
            'coordinates': rider.decode_polyline(route['polyline']),
            'durationSec': route['durationSec'],
            'distanceMeters': route['distanceMeters']}


@app.post('/trip/{trip_id}/tick')
async def trip_tick(trip_id: str, t: TickIn):
    """One step along the route: which area, and are we still on course."""
    trip = db.get_trip(trip_id)
    if not trip:
        raise HTTPException(404, 'no such trip')

    here = {'lat': t.lat, 'lng': t.lng}
    out = {'changed': False, 'on_route': True}

    # route deviation — sustained, so a side street round traffic is ignored
    if trip['route_polyline']:
        route = rider.decode_polyline(trip['route_polyline'])
        d = rider.dist_to_route(here, route)
        out['meters_off_route'] = d['offBy']
        if d['offBy'] > rider.DEVIATION_M:
            since = trip['off_route_since'] or time.time()
            ticks = (trip['off_route_ticks'] or 0) + 1
            db.update_trip(trip_id, off_route_since=since, off_route_ticks=ticks)
            held = time.time() - since
            out.update({'off_route': True, 'off_route_seconds': round(held),
                        'off_route_ticks': ticks})
            # Sustained, measured two ways: how long the car stayed out there
            # and how many position reports agreed. A slow or sparse feed must
            # not make the rule impossible to fire.
            if held >= rider.DEVIATION_HOLD_S or ticks >= rider.DEVIATION_HOLD_N:
                out['on_route'] = False
                if not trip['deviation_reported']:
                    db.update_trip(trip_id, deviation_reported=1)
                    await record(trip_id, 'rider_app', 'route_deviation',
                                 {'meters': d['offBy'], 'held_s': round(held),
                                  'reports': ticks}, t.lat, t.lng)
        elif trip['off_route_since'] or trip['off_route_ticks']:
            db.update_trip(trip_id, off_route_since=None,
                           off_route_ticks=0, deviation_reported=0)
    if t.final:
        db.update_trip(trip_id, ended_at=time.time())

    area = await rider.reverse_geocode_area(http(), t.lat, t.lng)
    if not area or area == trip['last_area'] or db.area_seen(trip_id, area):
        return out

    message, cached = await rider.area_message(http(), area, t.lat, t.lng, t.lang)
    db.update_trip(trip_id, last_area=area)
    await record(trip_id, 'rider_app', 'area_entered',
                 {'area': area, 'message': message, 'cached': cached}, t.lat, t.lng)

    out.update({'changed': True, 'cached': cached,
                'area_name': area, 'message': message,
                'sent_at': time.time()})
    return out


@app.post('/trip/{trip_id}/ask')
async def trip_ask(trip_id: str, a: AskIn):
    trip = db.get_trip(trip_id)
    last = next((m['content'] for m in reversed(a.messages)
                 if m.get('role') == 'user'), '')

    intent = rider.classify_intent(last)
    etype = rider.INTENT_EVENT.get(intent)
    if etype and trip:
        await record(trip_id, 'rider_app', etype,
                     {'intent': intent, 'excerpt': last[:120]})

    route, dest = [], None
    if trip and trip['route_polyline']:
        route = rider.decode_polyline(trip['route_polyline'])
        dest = {'lat': trip['dropoff_lat'], 'lng': trip['dropoff_lng'],
                'address': trip['dropoff_address']}

    reply = await rider.run_guardian(
        http(), a.lang, a.messages, a.position, a.previous,
        dest, trip['pickup_address'] if trip else None, route)

    return {'reply': reply, 'intent': intent}


@app.post('/reset')
async def reset(keep_cache: bool = True):
    db.reset(keep_cache=keep_cache)
    FRAME_BUF.clear()
    await hub.broadcast({'kind': 'reset'})
    return {'ok': True, 'cache_kept': keep_cache}


# ---- websocket ----

@app.websocket('/ws/{role}')
async def ws(role: str, sock: WebSocket):
    await hub.join(role, sock)
    try:
        await sock.send_json({'kind': 'hello', 'role': role,
                              'trips': db.list_trips()})
        while True:
            await sock.receive_text()      # keepalive; clients send pings
    except WebSocketDisconnect:
        hub.leave(role, sock)
    except Exception:
        hub.leave(role, sock)

import drivers

@app.get('/drivers')
def driver_roster():
    return drivers.roster()


@app.get('/drivers/{driver_id}')
def driver_detail(driver_id: str):
    d = drivers.detail(driver_id)
    if not d:
        raise HTTPException(404, 'no such driver')
    return d


@app.post('/drivers/seed')
def driver_seed():
    """Five drivers with thirty days of history, for the demo roster."""
    return drivers.seed()
# ---- static pages (Parts 3, 5, 6 land in ../web) ----

WEB = os.path.join(os.path.dirname(__file__), '..', 'web')
if os.path.isdir(WEB):
    app.mount('/', StaticFiles(directory=WEB, html=True), name='web')
