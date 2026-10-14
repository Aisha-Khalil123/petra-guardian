"""Offline checks for rider.py. No API keys, no network.

Run:  python test_rider.py
"""

import asyncio, json, sys
import rider, db

ok = fail = 0

def check(label, got, want):
    global ok, fail
    good = got == want
    ok, fail = ok + good, fail + (not good)
    print(f"  [{'ok ' if good else 'ERR'}] {label:46s} {got if good else f'{got} != {want}'}")


print('\n-- polyline decoding -------------------------------------------')
# the canonical Google example: (38.5,-120.2) (40.7,-120.95) (43.252,-126.453)
pts = rider.decode_polyline('_p~iF~ps|U_ulLnnqC_mqNvxq`@')
check('three points decoded', len(pts), 3)
check('first point lat', round(pts[0]['lat'], 4), 38.5)
check('last point lng', round(pts[2]['lng'], 3), -126.453)


print('\n-- distance ----------------------------------------------------')
amman = {'lat': 31.9539, 'lng': 35.9106}
aqaba = {'lat': 29.5267, 'lng': 35.0078}
km = rider.haversine(amman, aqaba) / 1000
check('Amman to Aqaba is ~290km', 270 < km < 310, True)


print('\n-- distance to a planned route ---------------------------------')
route = [{'lat': 31.95, 'lng': 35.90}, {'lat': 31.96, 'lng': 35.91},
         {'lat': 31.97, 'lng': 35.92}]
on = rider.dist_to_route({'lat': 31.9601, 'lng': 35.9101}, route)
check('on route, within 150m', on['offBy'] < 150, True)
off = rider.dist_to_route({'lat': 31.9600, 'lng': 35.9800}, route)
check('off route, beyond 500m', off['offBy'] > 500, True)
# off beside the START of the route: the whole route is still ahead
early = rider.dist_to_route({'lat': 31.9400, 'lng': 35.9000}, route)
check('route still ahead counted', early['remaining'] > 1000, True)
# past the END: nothing left to drive
late = rider.dist_to_route({'lat': 31.9800, 'lng': 35.9800}, route)
check('past the end, nothing remaining', late['remaining'], 0)


print('\n-- Jordan filter on Wikipedia ----------------------------------')
check('Amman article accepted', rider._is_jordan('A district of Amman'), True)
check('article elsewhere rejected', rider._is_jordan('A town in Ohio, USA'), False)
check('Arabic accepted', rider._is_jordan('حي في عمان'), True)


print('\n-- area name normalisation -------------------------------------')
check('Al-Jubeiha', rider._norm('Al-Jubeiha'), 'jubeiha')
check('Abu Nseir', rider._norm('Abu Nseir'), 'abunseir')


print('\n-- intent classifier -------------------------------------------')
cases = [
    ('Where is the nearest pharmacy?',            'benign'),
    ('help me please',                            'immediate_threat'),
    ('ساعدني',                                     'immediate_threat'),
    ("the driver won't stop",                     'refusal_to_stop'),
    ('this is a long way round isn\'t it',        'covert_help_request'),
    ('طريق طويل',                                  'covert_help_request'),
    ('are we still going the right way?',         'route_concern'),
]
for text, want in cases:
    check(f'"{text[:34]}"', rider.classify_intent(text), want)

check('threat escalates',   rider.INTENT_EVENT['immediate_threat'], 'rider_threat')
check('route concern does not', rider.INTENT_EVENT['route_concern'], None)


print('\n-- cache round trip --------------------------------------------')
db.reset(keep_cache=False)
rider.cache_put('t:1', {'hello': 'world'})
check('value survives', rider.cache_get('t:1'), {'hello': 'world'})
check('missing key is None', rider.cache_get('t:nope'), None)
check('cell key rounds', rider._cell(31.95391, 35.91062), '31.954,35.911')


print('\n-- area message cache ------------------------------------------')
db.conn.execute(
    'INSERT OR REPLACE INTO areas (name, language, lat, lng, message, updated) '
    'VALUES (?,?,?,?,?,?)', ('Abu Nseir', 'en', 32.05, 35.86, 'cached text', 0))
db.conn.commit()

async def cached():
    return await rider.area_message(None, 'Abu Nseir', 32.05, 35.86, 'en')
msg, was_cached = asyncio.run(cached())
check('served from cache', (msg, was_cached), ('cached text', True))


print('\n-- the agent loop, against a stubbed Claude --------------------')
# Replays a real two-turn tool_use exchange: the model calls a tool, gets a
# result, then writes the message. Proves the loop wiring without a key.
turns = [
    ([{'type': 'tool_use', 'id': 'a1', 'name': 'get_area_background',
       'input': {'area_name': 'Abu Nseir'}}], 'tool_use'),
    ([{'type': 'text', 'text': 'Abu Nseir\nA district in north Amman.'}], 'end_turn'),
]
async def fake_claude(client, messages, system, tools, max_tokens=1500):
    return turns.pop(0)

async def fake_bg(client, name):
    return {'found': True, 'summary': 'A district in north Amman.', 'url': None}

rider.call_claude = fake_claude
rider.get_area_background = fake_bg

async def agent():
    return await rider.run_area_agent(None, 'Abu Nseir', 32.05, 35.86, 'en')
res = asyncio.run(agent())
check('agent produced a message', res['message'].startswith('Abu Nseir'), True)
check('tool output captured', res['background']['found'], True)
check('loop consumed both turns', len(turns), 0)


print('\n-- prompt integrity --------------------------------------------')
sys_en = rider.area_system('en')
check('forces tools before writing', 'MUST call' in sys_en, True)
check('forbids placeholders', 'never write a placeholder' in sys_en, True)
check('arabic prompt switches language', 'Arabic' in rider.area_system('ar'), True)
g = rider.guardian_system('en', {'lat': 0, 'lng': 0}, 'A', 'B')
check('chat told not to invent facts', 'Never invent' in g, True)
check('chat does not direct to 911', '911' not in g, True)

db.reset(keep_cache=False)
print(f'\n{ok} passed, {fail} failed\n')
sys.exit(1 if fail else 0)
