"""Replay a scripted ride into the running system.

    python replay.py scenarios/pothole.json
    python replay.py --all
    python replay.py --list

Nothing here decides anything. It posts readings and events on a timer to
the same endpoints the phone and the camera use, then reads the trip back
and compares it to what the scenario said should happen.

Watch the Operations view while it runs.
"""

import json, sys, time, glob, os
import urllib.request, urllib.error

BASE = os.getenv('PG_BASE', 'http://localhost:8000')
HERE = os.path.dirname(os.path.abspath(__file__))

GREEN, RED, DIM, OFF = '\033[32m', '\033[31m', '\033[90m', '\033[0m'


def call(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read() or b'{}')
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b'{}')
    except urllib.error.URLError:
        print(f'\n  {BASE} is not answering. Start uvicorn first.\n')
        sys.exit(2)


def run(path, quiet=False):
    sc = json.load(open(path))
    trip = sc.get('trip') or ('sc-' + os.path.basename(path).replace('.json', ''))

    call('POST', f'/trips/{trip}/clear')      # a rerun starts from nothing
    call('POST', '/trips', {'trip_id': trip})
    if not quiet:
        print(f'\n  {sc["name"]}')
        if sc.get('note'):
            print(f'  {DIM}{sc["note"]}{OFF}')
        print(f'  {DIM}trip {trip}{OFF}\n')

    t0 = time.time()
    for e in sc['events']:
        wait = e.get('at', 0) - (time.time() - t0)
        if wait > 0:
            time.sleep(wait)

        kind = e.get('type')
        if e.get('sensor', True) and kind in ('harsh_brake', 'rapid_accel',
                                              'sharp_corner', 'speeding'):
            body = {k: v for k, v in e.items() if k not in ('at', 'sensor')}
            _, r = call('POST', f'/telematics/{trip}', body)
            mark = f'{GREEN}counted{OFF}' if r.get('accepted') else f'{DIM}dismissed{OFF}'
            if not quiet:
                print(f'   {e["at"]:>4}s  {kind:16s} {mark}  {DIM}{r.get("reason","")}{OFF}')
        else:
            body = {'source': e.get('source', 'replay'), 'type': kind,
                    'payload': e.get('payload', {})}
            _, r = call('POST', f'/event/{trip}', body)
            if not quiet:
                print(f'   {e["at"]:>4}s  {kind:16s} {GREEN}counted{OFF}  '
                      f'{DIM}score {r.get("score")} · {r.get("tier")}{OFF}')

    if sc.get('settle'):
        time.sleep(sc['settle'])

    return verify(trip, sc, quiet)


def verify(trip, sc, quiet):
    _, t = call('GET', f'/trips/{trip}')
    _, evs = call('GET', f'/trips/{trip}/events')
    counts = {}
    for e in evs:
        counts[e['type']] = counts.get(e['type'], 0) + 1

    want = sc.get('expect', {})
    fails = []

    if 'tier' in want and t.get('tier') != want['tier']:
        fails.append(f'tier {t.get("tier")}, expected {want["tier"]}')
    if 'state' in want and t.get('state') != want['state']:
        fails.append(f'state {t.get("state")}, expected {want["state"]}')
    if 'max_score' in want and (t.get('risk_score') or 0) > want['max_score']:
        fails.append(f'score {t.get("risk_score")} over {want["max_score"]}')
    if 'min_score' in want and (t.get('risk_score') or 0) < want['min_score']:
        fails.append(f'score {t.get("risk_score")} under {want["min_score"]}')
    for etype, n in (want.get('events') or {}).items():
        if counts.get(etype, 0) != n:
            fails.append(f'{counts.get(etype, 0)}x {etype}, expected {n}')

    if not quiet:
        print(f'\n  final  score {t.get("risk_score")}  tier {t.get("tier")}  '
              f'state {t.get("state")}')
        if fails:
            print(f'  {RED}FAIL{OFF}  ' + '; '.join(fails))
        else:
            print(f'  {GREEN}PASS{OFF}  {sc.get("because", "behaved as expected")}')
        print()

    return not fails, t, fails


def main():
    args = sys.argv[1:]
    files = sorted(glob.glob(os.path.join(HERE, 'scenarios', '*.json')))

    if not args or args[0] == '--list':
        for f in files:
            sc = json.load(open(f))
            tag = 'escalates' if sc.get('expect', {}).get('tier') not in (None, 'nominal') \
                  else 'stays quiet'
            print(f'  {os.path.basename(f):28s} {tag:12s} {sc["name"]}')
        print(f'\n  python replay.py scenarios/<file>.json\n  python replay.py --all\n')
        return

    if args[0] == '--all':
        print(f'\n  Running {len(files)} scenarios. This takes a few minutes.\n')
        rows, passed = [], 0
        for f in files:
            ok, t, fails = run(f, quiet=True)
            passed += ok
            sc = json.load(open(f))
            rows.append((os.path.basename(f), sc['name'], t.get('tier'),
                         t.get('risk_score'), ok, fails))
            print(f'  [{GREEN+"pass"+OFF if ok else RED+"FAIL"+OFF}] '
                  f'{sc["name"][:44]:46s} {str(t.get("risk_score")):>6}  {t.get("tier")}')
            if fails:
                print(f'         {DIM}{"; ".join(fails)}{OFF}')
        print(f'\n  {passed} of {len(files)} behaved as expected\n')
        sys.exit(0 if passed == len(files) else 1)

    path = args[0] if os.path.isabs(args[0]) else os.path.join(HERE, args[0])
    ok, _, _ = run(path)
    sys.exit(0 if ok else 1)


main()
