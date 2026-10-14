"""Walks the operator flow the dashboard drives, against a running server.

    uvicorn main:app --port 8000      (terminal 1)
    python test_ops.py                (terminal 2)

Every line is a real request. This is the demo path: risk builds from the
camera, the incident raises itself, the operator verifies and escalates, the
gate refuses once and approves once, and the record closes.
"""

import json, time, sys, urllib.request, urllib.error

BASE = 'http://localhost:8000'
TRIP = 'ops-demo'
ok = fail = 0


def call(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read() or b'{}')
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b'{}')
    except urllib.error.URLError:
        print('\n  Server is not running. Start uvicorn first.\n')
        sys.exit(1)


def step(label, got, want):
    global ok, fail
    good = got == want
    ok, fail = ok + good, fail + (not good)
    print(f'  [{"ok " if good else "ERR"}] {label:44s} {got if good else f"{got} != {want}"}')


print('\n-- a clean board --------------------------------------------')
call('POST', '/reset')
call('POST', '/trips', {'trip_id': TRIP})
_, t = call('GET', f'/trips/{TRIP}')
step('new trip starts in monitoring', t['state'], 'monitoring')

print('\n-- the camera keeps seeing a phone --------------------------')
for i in range(3):
    _, e = call('POST', f'/event/{TRIP}',
                {'source': 'driver_vision', 'type': 'phone_use',
                 'payload': {'confidence': 0.91}})
    print(f'   phone_use {i+1}   score {e["score"]:5}  tier {e["tier"]}')
    time.sleep(0.2)

_, t = call('GET', f'/trips/{TRIP}')
step('risk raised the incident by itself', t['state'], 'elevated')

print('\n-- the operator checks on the rider -------------------------')
s, _ = call('POST', f'/trips/{TRIP}/checkin')
step('check-in sent to the rider', s, 200)

print('\n-- moves the state machine refuses --------------------------')
s, _ = call('POST', f'/trips/{TRIP}/state', {'to': 'dispatched'})
step('cannot jump straight to dispatched', s, 409)
s, _ = call('POST', f'/trips/{TRIP}/state', {'to': 'resolved'})
step('cannot resolve before escalating', s, 409)

print('\n-- the moves it allows --------------------------------------')
s, t = call('POST', f'/trips/{TRIP}/state', {'to': 'verifying'})
step('elevated -> verifying', t.get('state'), 'verifying')
s, t = call('POST', f'/trips/{TRIP}/state', {'to': 'escalated'})
step('verifying -> escalated', t.get('state'), 'escalated')

print('\n-- the drone gate says no -----------------------------------')
_, g = call('POST', f'/gate/{TRIP}',
            {'drone_eta_s': 240, 'ambulance_eta_s': 900, 'wind_ms': 19,
             'rain': True, 'battery_pct': 28, 'in_nofly': False})
for k, v in g['checks'].items():
    print(f'     {"pass" if v else "FAIL"}  {k}')
step('refused', g['approved'], False)
step('names why', sorted(g['failed']), ['battery', 'weather'])

print('\n-- and the same gate says yes -------------------------------')
_, g = call('POST', f'/gate/{TRIP}',
            {'drone_eta_s': 240, 'ambulance_eta_s': 900, 'wind_ms': 5,
             'rain': False, 'battery_pct': 82, 'in_nofly': False})
step('approved', g['approved'], True)
step('a person still has to send it', g['requires_human_confirm'], True)

print('\n-- the operator sends it ------------------------------------')
s, t = call('POST', f'/gate/{TRIP}/confirm')
step('escalated -> dispatched', t.get('state'), 'dispatched')

print('\n-- and closes the record ------------------------------------')
_, t = call('POST', f'/trips/{TRIP}/state', {'to': 'resolved'})
step('dispatched -> resolved', t.get('state'), 'resolved')
_, t = call('POST', f'/trips/{TRIP}/state', {'to': 'closed'})
step('resolved -> closed', t.get('state'), 'closed')

print('\n-- what the record kept -------------------------------------')
_, evs = call('GET', f'/trips/{TRIP}/events')
step('nothing was lost', len(evs) >= 14, True)
for e in reversed(evs):
    detail = e['payload'].get('to') or e['payload'].get('confidence') or ''
    print(f'     {e["source"]:14s} {e["type"]:22s} {detail}')

print(f'\n{ok} passed, {fail} failed\n')
sys.exit(1 if fail else 0)
