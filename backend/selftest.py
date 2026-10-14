"""Exercises the backend end to end. No browser, no model, no camera.

Run the server first:
    uvicorn main:app --port 8000
Then:
    python selftest.py

Every line printed is a real request against the running server.
"""

import time, json, sys
import urllib.request

BASE = 'http://localhost:8000'
TRIP = 'demo1'


def call(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read() or b'{}')
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b'{}')


def show(label, status, body):
    mark = 'ok ' if status < 400 else 'ERR'
    print(f'  [{mark}] {label:38s} {status}  {json.dumps(body)[:90]}')


print('\n-- reset --------------------------------------------------')
show('wipe database', *call('POST', '/reset'))
show('health', *call('GET', '/health'))

print('\n-- start a trip -------------------------------------------')
show('create trip', *call('POST', '/trips',
     {'trip_id': TRIP, 'driver': 'Ahmad K.', 'rider': 'Guest'}))

print('\n-- feed events, watch the score climb ---------------------')
for etype in ['harsh_brake', 'phone_use', 'phone_use', 'speeding',
              'reaching_behind', 'phone_use']:
    st, body = call('POST', f'/event/{TRIP}',
                    {'source': 'test', 'type': etype})
    print(f'  {etype:18s} -> score {body.get("score"):5} '
          f'tier {body.get("tier")}')
    time.sleep(0.15)

print('\n-- decay: an old event should count for less --------------')
st, t = call('GET', f'/trips/{TRIP}')
print(f'  current score {t["risk_score"]}  tier {t["tier"]}')

print('\n-- state machine ------------------------------------------')
show('monitoring -> dispatched (illegal)',
     *call('POST', f'/trips/{TRIP}/state', {'to': 'dispatched'}))
show('monitoring -> sos_raised',
     *call('POST', f'/trips/{TRIP}/state', {'to': 'sos_raised'}))
show('sos_raised -> verifying',
     *call('POST', f'/trips/{TRIP}/state', {'to': 'verifying'}))
show('verifying -> escalated',
     *call('POST', f'/trips/{TRIP}/state', {'to': 'escalated'}))

print('\n-- dispatch gate: approve case ----------------------------')
st, g = call('POST', f'/gate/{TRIP}', {
    'drone_eta_s': 240, 'ambulance_eta_s': 900,
    'wind_ms': 5, 'rain': False, 'battery_pct': 82, 'in_nofly': False})
print(f'  approved={g["approved"]}  failed={g["failed"]}')
for k, v in g['checks'].items():
    print(f'    {"PASS" if v else "FAIL"}  {k}')

print('\n-- dispatch gate: refuse case (high wind, low battery) ----')
st, g = call('POST', f'/gate/{TRIP}', {
    'drone_eta_s': 240, 'ambulance_eta_s': 900,
    'wind_ms': 18, 'rain': True, 'battery_pct': 30, 'in_nofly': False})
print(f'  approved={g["approved"]}  failed={g["failed"]}')
for k, v in g['checks'].items():
    print(f'    {"PASS" if v else "FAIL"}  {k}')

print('\n-- human confirm still required ---------------------------')
show('confirm dispatch', *call('POST', f'/gate/{TRIP}/confirm'))
show('dispatched -> resolved',
     *call('POST', f'/trips/{TRIP}/state', {'to': 'resolved'}))
show('resolved -> closed',
     *call('POST', f'/trips/{TRIP}/state', {'to': 'closed'}))

print('\n-- incident record ----------------------------------------')
st, evs = call('GET', f'/trips/{TRIP}/events')
print(f'  {len(evs)} events logged for {TRIP}')
for e in reversed(evs[:14]):
    print(f'    {e["source"]:14s} {e["type"]}')

print('\ndone.\n')
