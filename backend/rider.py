"""Rider-side intelligence: route, area guide, and the in-ride chat.

Ported from the TanStack prototype, with three changes:
  - calls Google and Anthropic directly instead of through a gateway
  - caches every area message in SQLite, so a rehearsed route runs offline
  - the chat no longer decides escalation; a fixed classifier does, and
    rules.py decides what the escalation means

Environment:
  GOOGLE_MAPS_API_KEY   Places, Routes and Geocoding must be enabled
  ANTHROPIC_API_KEY
  PG_CLAUDE_MODEL       optional, defaults below
"""

import os, json, math, time, asyncio
import httpx

import db

GOOGLE_KEY    = os.getenv('GOOGLE_MAPS_API_KEY', '')
ANTHROPIC_KEY = os.getenv('ANTHROPIC_API_KEY', '')
MODEL         = os.getenv('PG_CLAUDE_MODEL', 'claude-sonnet-5-5')

ROUTES_HOST  = 'https://routes.googleapis.com'
PLACES_HOST  = 'https://places.googleapis.com'
GEOCODE_HOST = 'https://maps.googleapis.com'
CLAUDE_URL   = 'https://api.anthropic.com/v1/messages'

LANGUAGES = {'en': 'English', 'ar': 'Arabic'}

OFF_ROUTE_M      = 150     # chat threshold: "are we still on the road?"
DEVIATION_M      = 500     # event threshold: worth telling the operator
DEVIATION_HOLD_S = 15      # sustained for this long before it counts
DEVIATION_HOLD_N = 5       # or this many consecutive position reports

# ------------------------------------------------------------------ geometry

def haversine(a, b):
    R = 6371000.0
    to_r = math.radians
    d_lat = to_r(b['lat'] - a['lat'])
    d_lng = to_r(b['lng'] - a['lng'])
    h = (math.sin(d_lat / 2) ** 2
         + math.cos(to_r(a['lat'])) * math.cos(to_r(b['lat'])) * math.sin(d_lng / 2) ** 2)
    return 2 * R * math.asin(math.sqrt(h))


def decode_polyline(s):
    """Google's encoded polyline -> list of {lat, lng}."""
    pts, i, lat, lng = [], 0, 0, 0
    while i < len(s):
        for which in (0, 1):
            shift, result = 0, 0
            while True:
                b = ord(s[i]) - 63
                i += 1
                result |= (b & 0x1f) << shift
                shift += 5
                if b < 0x20:
                    break
            delta = ~(result >> 1) if result & 1 else result >> 1
            if which == 0:
                lat += delta
            else:
                lng += delta
        pts.append({'lat': lat / 1e5, 'lng': lng / 1e5})
    return pts


def dist_to_route(p, route):
    """Closest point on the planned route, and how much route is left after it."""
    best, idx = float('inf'), 0
    for i, q in enumerate(route):
        d = haversine(p, q)
        if d < best:
            best, idx = d, i
    remaining = sum(haversine(route[i], route[i + 1])
                    for i in range(idx, len(route) - 1))
    return {'offBy': round(best), 'remaining': round(remaining)}


# --------------------------------------------------------------------- cache
# Everything the network returns is cached. Rehearse a route once and the
# demo runs with the wifi unplugged.

def cache_get(key):
    row = db.conn.execute('SELECT value FROM api_cache WHERE key=?', (key,)).fetchone()
    return json.loads(row['value']) if row else None


def cache_put(key, value):
    db.conn.execute(
        'INSERT OR REPLACE INTO api_cache (key, value, ts) VALUES (?,?,?)',
        (key, json.dumps(value), time.time()))
    db.conn.commit()


def _cell(lat, lng, places=3):
    return f'{round(lat, places)},{round(lng, places)}'


# ----------------------------------------------------------------- google

async def _google(client, url, *, method='GET', body=None, field_mask=None):
    if not GOOGLE_KEY:
        raise RuntimeError('GOOGLE_MAPS_API_KEY is not set')
    headers = {'X-Goog-Api-Key': GOOGLE_KEY, 'Content-Type': 'application/json'}
    if field_mask:
        headers['X-Goog-FieldMask'] = field_mask
    r = await (client.post(url, headers=headers, json=body) if method == 'POST'
               else client.get(url, headers=headers))
    if r.status_code >= 400:
        raise RuntimeError(f'Google {url.split("/")[2]} failed [{r.status_code}]: {r.text[:200]}')
    return r.json()


async def compute_route(client, origin, dest):
    key = f'route:{_cell(origin["lat"], origin["lng"], 4)}:{_cell(dest["lat"], dest["lng"], 4)}'
    hit = cache_get(key)
    if hit:
        return hit
    data = await _google(
        client, f'{ROUTES_HOST}/directions/v2:computeRoutes', method='POST',
        field_mask='routes.polyline.encodedPolyline,routes.duration,routes.distanceMeters',
        body={
            'origin': {'location': {'latLng': {'latitude': origin['lat'], 'longitude': origin['lng']}}},
            'destination': {'location': {'latLng': {'latitude': dest['lat'], 'longitude': dest['lng']}}},
            'travelMode': 'DRIVE',
        })
    r = (data.get('routes') or [None])[0]
    if not r or not r.get('polyline', {}).get('encodedPolyline'):
        raise RuntimeError('No drivable route between these locations')
    out = {
        'polyline': r['polyline']['encodedPolyline'],
        'durationSec': int(str(r.get('duration', '0s')).rstrip('s') or 0),
        'distanceMeters': r.get('distanceMeters', 0),
    }
    cache_put(key, out)
    return out


# District-sized names, finest first. A rider inside Amman wants to hear
# "Jabal Amman", never "Amman" — so the city-sized types are a fallback for
# places with no finer division (Aqaba, Ein Al-Basha), not a candidate
# alongside them.
FINE_TYPES = ('neighborhood', 'sublocality_level_1', 'sublocality',
              'sublocality_level_2')
BROAD_TYPES = ('locality', 'administrative_area_level_2',
               'administrative_area_level_1')

AREA_TYPES = FINE_TYPES + BROAD_TYPES          # diag.py reports in this order


async def area_candidates(client, lat, lng):
    """District-sized names for this point, finest first.

    Only the first geocode result is read. Google returns progressively
    broader matches after it, and merging them pulls in names of areas that
    merely contain or neighbour the point — which is how a trip across Amman
    ends up being told about a district it never entered.
    """
    key = f'cand:{_cell(lat, lng)}'
    hit = cache_get(key)
    if hit is not None:
        return hit.get('names', [])

    data = await _google(
        client,
        f'{GEOCODE_HOST}/maps/api/geocode/json?latlng={lat},{lng}'
        f'&language=en&key={GOOGLE_KEY}')
    if data.get('status') not in ('OK', 'ZERO_RESULTS'):
        raise RuntimeError(f'Geocoding: {data.get("status")} '
                           f'{data.get("error_message", "")}'.strip())

    results = data.get('results') or []
    by_type = {}
    if results:
        for comp in results[0].get('address_components', []):
            name = comp.get('long_name')
            if not name or name.startswith('Unnamed'):
                continue
            for kind in (comp.get('types') or []):
                by_type.setdefault(kind, name)

    def pick(types):
        out, seen = [], set()
        for kind in types:
            name = by_type.get(kind)
            if name and name not in seen:
                seen.add(name)
                out.append(name)
        return out

    names = pick(FINE_TYPES) or pick(BROAD_TYPES)

    cache_put(key, {'names': names})
    return names


async def reverse_geocode_area(client, lat, lng):
    """The district name to announce.

    Google gives several names for one point — a neighborhood, a district,
    a city. Which one is most useful varies: at the Citadel the neighborhood
    (Jabal Al Qala'a) has no article but the district (Al Madinah) does; on
    Rainbow Street it is the other way round. So prefer the finest name that
    Wikipedia actually covers, and fall back to the finest name overall.
    """
    names = await area_candidates(client, lat, lng)
    if not names:
        return None

    if wiki_ready():
        for name in names:
            bg = await get_area_background(client, name)
            if bg.get('found'):
                return name

    return names[0]


CATEGORY_TYPE = {'hospital': 'hospital', 'pharmacy': 'pharmacy',
                 'bus_stop': 'bus_stop', 'mosque': 'mosque'}


async def get_nearby_places(client, lat, lng, category):
    kind = CATEGORY_TYPE.get(category)
    if not kind:
        return {'category': category, 'results': [], 'note': 'unknown category'}

    key = f'near:{_cell(lat, lng)}:{category}'
    hit = cache_get(key)
    if hit:
        return hit

    data = await _google(
        client, f'{PLACES_HOST}/v1/places:searchNearby', method='POST',
        field_mask='places.displayName,places.shortFormattedAddress,places.location',
        body={
            'includedTypes': [kind],
            'maxResultCount': 2,
            'rankPreference': 'DISTANCE',
            'languageCode': 'en',
            'locationRestriction': {'circle': {
                'center': {'latitude': lat, 'longitude': lng}, 'radius': 3000}},
        })
    results = [{
        'name': p.get('displayName', {}).get('text'),
        'vicinity': p.get('shortFormattedAddress'),
        'distance_m': round(haversine({'lat': lat, 'lng': lng},
                                      {'lat': p['location']['latitude'],
                                       'lng': p['location']['longitude']})),
    } for p in (data.get('places') or [])]

    out = ({'category': category, 'results': results} if results
           else {'category': category, 'results': [], 'note': 'no verified place found nearby'})
    cache_put(key, out)
    return out


async def autocomplete(client, text, session_token):
    """Address suggestions, biased to Jordan.

    session_token groups the keystrokes and the final details call into one
    billable session, so a rider typing twenty characters costs one lookup.
    """
    data = await _google(
        client, f'{PLACES_HOST}/v1/places:autocomplete', method='POST',
        field_mask='suggestions.placePrediction.placeId,'
                   'suggestions.placePrediction.structuredFormat.mainText.text,'
                   'suggestions.placePrediction.structuredFormat.secondaryText.text',
        body={
            'input': text,
            'sessionToken': session_token,
            'includedRegionCodes': ['jo'],
            'languageCode': 'en',
            'locationBias': {'circle': {
                'center': {'latitude': 31.95, 'longitude': 35.91}, 'radius': 50000}},
        })
    out = []
    for s in (data.get('suggestions') or []):
        p = s.get('placePrediction')
        if not p:
            continue
        fmt = p.get('structuredFormat') or {}
        out.append({
            'placeId': p.get('placeId'),
            'main': (fmt.get('mainText') or {}).get('text', ''),
            'secondary': (fmt.get('secondaryText') or {}).get('text', ''),
        })
    return out


async def place_details(client, place_id, session_token=None):
    """Coordinates and a readable address for one suggestion."""
    key = f'place:{place_id}'
    hit = cache_get(key)
    if hit:
        return hit

    qs = f'?sessionToken={session_token}' if session_token else ''
    data = await _google(
        client, f'{PLACES_HOST}/v1/places/{place_id}{qs}',
        field_mask='id,displayName,formattedAddress,location')

    name = (data.get('displayName') or {}).get('text', '')
    addr = data.get('formattedAddress') or ''
    out = {
        'address': f'{name}, {addr}' if name and addr else (name or addr),
        'lat': data['location']['latitude'],
        'lng': data['location']['longitude'],
    }
    cache_put(key, out)
    return out


async def find_nearest(client, lat, lng, query, lang='en'):
    key = f'text:{_cell(lat, lng, 2)}:{query.lower()}'
    hit = cache_get(key)
    if hit:
        return hit

    data = await _google(
        client, f'{PLACES_HOST}/v1/places:searchText', method='POST',
        field_mask='places.displayName,places.shortFormattedAddress,places.location',
        body={
            'textQuery': query, 'languageCode': lang,
            'rankPreference': 'DISTANCE', 'maxResultCount': 3,
            'locationBias': {'circle': {
                'center': {'latitude': lat, 'longitude': lng}, 'radius': 5000}},
        })
    results = sorted([{
        'name': p.get('displayName', {}).get('text'),
        'address': p.get('shortFormattedAddress'),
        'distance_m': round(haversine({'lat': lat, 'lng': lng},
                                      {'lat': p['location']['latitude'],
                                       'lng': p['location']['longitude']})),
    } for p in (data.get('places') or [])], key=lambda x: x['distance_m'])

    out = ({'query': query, 'results': results} if results
           else {'query': query, 'results': [], 'note': 'nothing verified found nearby'})
    cache_put(key, out)
    return out


async def describe_location(client, lat, lng, lang='en'):
    data = await _google(
        client,
        f'{GEOCODE_HOST}/maps/api/geocode/json?latlng={lat},{lng}'
        f'&language={lang}&key={GOOGLE_KEY}')
    if data.get('status') not in ('OK', 'ZERO_RESULTS'):
        raise RuntimeError(f'Geocoding: {data.get("status")}')
    results = data.get('results') or []

    # Google falls back to a Plus Code ("2VCF+FXJ") where a point has no
    # street address. It means nothing to a rider, and two nearby points
    # share one — which reads as "you have arrived" when you have not.
    # Prefer the first result that carries a real street or landmark name.
    def is_plus_code(addr):
        head = (addr or '').split()[0] if addr else ''
        return '+' in head

    address = None
    for r in results:
        addr = r.get('formatted_address')
        if addr and not is_plus_code(addr):
            address = addr
            break
    if address is None and results:
        address = results[0].get('formatted_address')

    return {
        'address': address,
        'main_area': await reverse_geocode_area(client, lat, lng),
    }


# -------------------------------------------------------------- wikipedia

# Wikimedia blocks requests whose user agent carries no way to contact the
# operator — see https://w.wiki/4wJS. An app name alone gets a 403, so put a
# real address in WIKI_CONTACT (backend/.env).
WIKI_CONTACT = os.getenv('WIKI_CONTACT', '')

WIKI_HEADERS = {
    'User-Agent': (f'PetraGuardian/1.0 ({WIKI_CONTACT})' if WIKI_CONTACT
                   else 'PetraGuardian/1.0'),
    'Accept': 'application/json',
}


def wiki_ready():
    """False when WIKI_CONTACT is unset — every article lookup would 403."""
    return bool(WIKI_CONTACT)

JORDAN_WORDS = ('jordan', 'amman', 'zarqa', 'irbid', 'aqaba', 'balqa', 'madaba',
                'karak', 'jerash', 'salt', 'mafraq', "ma'an",
                'الأردن', 'عمان', 'عمّان', 'الزرقاء', 'إربد', 'البلقاء')


def _is_jordan(text):
    low = (text or '').lower()
    return any(w in low for w in JORDAN_WORDS)


def _norm(s):
    low = (s or '').lower()
    for prefix in ('al ', 'al-', 'el ', 'el-', 'um ', 'umm ', 'umm-', "tla' ", 'tla-'):
        if low.startswith(prefix):
            low = low[len(prefix):]
            break
    return ''.join(c for c in low if c.isalpha())



async def wiki_summary(client, host, title):
    """One article summary, or None if it doesn't exist or isn't about Jordan."""
    from urllib.parse import quote
    url = (f'https://{host}/api/rest_v1/page/summary/'
           + quote(title.replace(' ', '_'), safe=''))
    try:
        r = await client.get(url, headers=WIKI_HEADERS, follow_redirects=True)
        if r.status_code == 403:
            # not "no article" — the request itself was refused
            raise RuntimeError(
                'Wikipedia refused the request. Set WIKI_CONTACT in '
                'backend/.env to an email address.')
        if r.status_code >= 400:
            return None
        j = r.json()
    except RuntimeError:
        raise
    except Exception:
        return None

    if j.get('type') == 'disambiguation' or not j.get('extract'):
        return None
    if not _is_jordan(f"{j.get('extract','')} {j.get('description','')}"):
        return None
    return {'found': True, 'title': j.get('title'), 'summary': j.get('extract'),
            'url': (j.get('content_urls') or {}).get('desktop', {}).get('page')}


async def get_area_background(client, area_name):
    """Wikipedia summary for a Jordanian area, or found:false.

    Every candidate is filtered against Jordan place names, so an article
    about a same-named place elsewhere can never be used.
    """
    key = f'wiki:{area_name.lower()}'
    hit = cache_get(key)
    if hit is not None:
        return hit

    if not wiki_ready():
        return {'found': False,
                'result': 'WIKI_CONTACT is not set — article lookup disabled'}

    for title in (f'{area_name}, Jordan', f'{area_name}, Amman', area_name):
        s = await wiki_summary(client, 'en.wikipedia.org', title)
        if s:
            cache_put(key, s)
            return s

    stem = _norm(area_name)[:5]
    for host in ('en.wikipedia.org', 'ar.wikipedia.org'):
        try:
            q = (f'{area_name} عمان الأردن' if host.startswith('ar')
                 else f'{area_name} Amman Jordan')
            r = await client.get(
                f'https://{host}/w/api.php', headers=WIKI_HEADERS,
                follow_redirects=True,
                params={'action': 'query', 'list': 'search', 'format': 'json',
                        'srlimit': 4, 'srsearch': q})
            if r.status_code >= 400:
                continue
            for h in (r.json().get('query', {}).get('search') or []):
                if host.startswith('en') and stem and stem not in _norm(h['title']):
                    continue
                s = await wiki_summary(client, host, h['title'])
                if s:
                    cache_put(key, s)
                    return s
        except Exception:
            continue

    out = {'found': False, 'result': 'no article found'}
    cache_put(key, out)
    return out


# ----------------------------------------------------------------- claude

async def call_claude(client, messages, system, tools, max_tokens=1500):
    if not ANTHROPIC_KEY:
        raise RuntimeError('ANTHROPIC_API_KEY is not set')
    r = await client.post(
        CLAUDE_URL,
        headers={'x-api-key': ANTHROPIC_KEY,
                 'anthropic-version': '2023-06-01',
                 'Content-Type': 'application/json'},
        json={'model': MODEL, 'max_tokens': max_tokens,
              'system': system, 'tools': tools, 'messages': messages},
        timeout=60)
    if r.status_code >= 400:
        raise RuntimeError(f'Claude failed [{r.status_code}]: {r.text[:300]}')
    j = r.json()
    return j.get('content', []), j.get('stop_reason', 'end_turn')


def _text_of(content):
    out = ''.join(b.get('text', '') for b in content if b.get('type') == 'text')
    return out.replace('**', '').replace('__', '').strip()


# ------------------------------------------------------- area guide agent

AREA_TOOLS = [
    {'name': 'get_area_background',
     'description': 'Fetch the real Wikipedia summary for an area in Jordan. Returns found:false if no article exists.',
     'input_schema': {'type': 'object',
                      'properties': {'area_name': {'type': 'string'}},
                      'required': ['area_name']}},
    {'name': 'get_nearby_places',
     'description': 'Find up to 2 real nearby places of a category around a coordinate using Google Places.',
     'input_schema': {'type': 'object',
                      'properties': {'lat': {'type': 'number'},
                                     'lng': {'type': 'number'},
                                     'category': {'type': 'string',
                                                  'enum': list(CATEGORY_TYPE)}},
                      'required': ['lat', 'lng', 'category']}},
]


def area_system(lang):
    return (
        'You are a local guide for PetraRide, a ride-hailing app in Jordan. You will be '
        'given the name of the MAIN area (district) the car is passing through and its '
        'coordinates. You MUST call get_area_background once and get_nearby_places once '
        'per category (hospital, pharmacy, bus_stop, mosque) before writing anything. '
        'Using ONLY the real data these tools return, write a rider-facing message about '
        'the area as a whole with this structure:\n'
        '1. A first line naming the area (in the output language).\n'
        '2. One paragraph (3-5 sentences) with the most important facts about the area and '
        'its historical value if the article mentions any, drawn only from '
        'get_area_background. If no article was found, skip this paragraph entirely rather '
        'than inventing anything, and do not mention that it is missing.\n'
        '3. A short line like "Nearby essentials:" then a compact list of the closest '
        'hospital/medical center, pharmacy, bus stop and mosque, using only names and '
        'distances actually returned by the tool, each on its own line starting with "- ". '
        'Omit any category the tool found nothing for — never write a placeholder name. If '
        'every category is empty, say honestly that no verified landmark was found nearby.\n'
        f'Write the ENTIRE message in {LANGUAGES.get(lang, "English")}. Place names may be '
        'transliterated naturally. Keep the tone warm and reassuring, suitable for both '
        'Jordanian locals and tourists. Output plain text only: no markdown, no asterisks, '
        'no emoji.')


async def run_area_agent(client, area_name, lat, lng, lang='en'):
    messages = [{'role': 'user',
                 'content': f'Area name: {area_name}\nCoordinates: lat {lat}, lng {lng}'}]
    background, nearby = None, {}

    for _ in range(12):
        content, stop = await call_claude(client, messages, area_system(lang), AREA_TOOLS)
        messages.append({'role': 'assistant', 'content': content})

        if stop != 'tool_use':
            return {'message': _text_of(content) or 'No verified landmark found nearby.',
                    'background': background, 'nearby': nearby}

        results = []
        for b in [b for b in content if b.get('type') == 'tool_use']:
            try:
                if b['name'] == 'get_area_background':
                    out = await get_area_background(client, str(b['input']['area_name']))
                    background = out
                else:
                    out = await get_nearby_places(client, float(b['input']['lat']),
                                                  float(b['input']['lng']),
                                                  str(b['input']['category']))
                    nearby[b['input']['category']] = out
            except Exception as e:
                out = {'error': str(e)}
            results.append({'type': 'tool_result', 'tool_use_id': b['id'],
                            'content': json.dumps(out, ensure_ascii=False)})
        messages.append({'role': 'user', 'content': results})

    raise RuntimeError('Area agent did not finish')


async def area_message(client, area_name, lat, lng, lang='en'):
    """Cached per (area, language). Second pass through an area is free."""
    row = db.conn.execute(
        'SELECT message FROM areas WHERE name=? AND language=?',
        (area_name, lang)).fetchone()
    if row:
        return row['message'], True

    result = await run_area_agent(client, area_name, lat, lng, lang)
    bg = result.get('background') or {}
    db.conn.execute(
        'INSERT OR REPLACE INTO areas '
        '(name, language, lat, lng, general_info, source_url, nearby, message, updated) '
        'VALUES (?,?,?,?,?,?,?,?,?)',
        (area_name, lang, lat, lng,
         bg.get('summary') if bg.get('found') else None,
         bg.get('url') if bg.get('found') else None,
         json.dumps(result.get('nearby'), ensure_ascii=False),
         result['message'], time.time()))
    db.conn.commit()
    return result['message'], False


# ------------------------------------------------------------ route check

async def check_route(client, position, previous, destination, route):
    now = dist_to_route(position, route)
    on_route = now['offBy'] <= OFF_ROUTE_M
    out = {
        'on_planned_route': on_route,
        'meters_from_planned_route': now['offBy'],
        'remaining_planned_km': round(now['remaining'] / 1000, 1),
        'destination': destination.get('address'),
    }
    if not on_route:
        try:
            fresh = await compute_route(client, position, destination)
            out['fresh_route_from_here'] = {
                'km': round(fresh['distanceMeters'] / 1000, 1),
                'minutes': round(fresh['durationSec'] / 60)}
        except Exception:
            pass
        if previous:
            out['moving_toward_destination'] = (
                haversine(position, destination) < haversine(previous, destination))
    return out


# -------------------------------------------------- intent classification
# The chat replies; this decides. A fixed table, never the model — so every
# escalation can be explained after the fact.

INTENTS = {
    'immediate_threat': ['help me', 'i am scared', "i'm scared", 'threatened',
                         'he is following', 'ساعدني', 'خايفة', 'خايف', 'النجدة'],
    'refusal_to_stop':  ["won't stop", 'wont stop', 'refused to stop',
                         'ما بوقف', 'مش واقف', 'رفض يوقف'],
    'covert_help_request': ['long way', 'wrong direction', 'not the way',
                            'different route', 'طريق طويل', 'مو الطريق', 'غير الطريق'],
    'route_concern': ['are we still', 'unfamiliar', 'where are we going',
                      'هل ما زلنا', 'وين رايحين', 'الطريق غريب'],
}

INTENT_EVENT = {
    'immediate_threat':    'rider_threat',
    'refusal_to_stop':     'rider_concern',
    'covert_help_request': 'rider_concern',
    'route_concern':       None,        # logged by the chat, never escalated
}


def classify_intent(text):
    low = (text or '').lower()
    for intent, words in INTENTS.items():
        if any(w in low for w in words):
            return intent
    return 'benign'


# ------------------------------------------------------- guardian chat

GUARDIAN_TOOLS = [
    {'name': 'where_am_i',
     'description': 'Real current street address and main area of the car.',
     'input_schema': {'type': 'object', 'properties': {}, 'required': []}},
    {'name': 'find_nearest_place',
     'description': "Find the real nearest places matching a search like 'pharmacy', 'ATM', "
                    "'hospital', 'police station' around the car's current position.",
     'input_schema': {'type': 'object',
                      'properties': {'query': {'type': 'string'}},
                      'required': ['query']}},
    {'name': 'check_route',
     'description': 'Check whether the car is on the planned route, how far is left, and if '
                    'it has left the route, whether it is still heading to the destination.',
     'input_schema': {'type': 'object', 'properties': {}, 'required': []}},
]


def guardian_system(lang, position, pickup, destination):
    name = LANGUAGES.get(lang, 'English')
    ctx = (f'ride in progress. Pickup: {pickup}. Destination: {destination}.'
           if position else 'no ride in progress.')
    return (
        'You are "Ride Guardian", the in-ride assistant of PetraRide, a ride-hailing app in '
        'Jordan. You help the rider with anything about their CURRENT ride: where they are, '
        'the nearest places of any kind, whether the road leads to their destination, time '
        'and distance left, and general reassurance.\n'
        'Rules:\n'
        '- Always use your tools for facts about location, places and the route. Never '
        'invent names, addresses, distances or times.\n'
        '- If the rider feels the road is unfamiliar: call check_route. If the car is on the '
        'planned route, or off it but moving toward the destination, calmly reassure them '
        'and say how much is left. If the car has left the route and is NOT moving toward '
        'the destination, say so clearly but calmly and suggest they politely ask the driver.\n'
        '- The safety team is already watching this trip. Do not tell the rider to call '
        'emergency services yourself; say that help can be reached through the app if they '
        'feel unsafe.\n'
        '- If no ride is in progress, say so and help with general questions only.\n'
        '- Politely decline questions unrelated to the ride.\n'
        f'- Reply in {name} only, even if the rider writes in another language. Keep replies '
        'short (2-5 sentences), warm and calm, plain text without markdown.\n'
        f'Ride context: {ctx}')


async def run_guardian(client, lang, messages, position, previous,
                       destination, pickup_address, route):
    system = guardian_system(lang, position, pickup_address,
                             (destination or {}).get('address'))
    convo = [{'role': m['role'], 'content': m['content']} for m in messages]

    for _ in range(8):
        content, stop = await call_claude(client, convo, system, GUARDIAN_TOOLS)
        convo.append({'role': 'assistant', 'content': content})

        if stop != 'tool_use':
            return _text_of(content)

        results = []
        for b in [b for b in content if b.get('type') == 'tool_use']:
            try:
                if not position:
                    out = {'error': 'no ride in progress, GPS position unknown'}
                elif b['name'] == 'where_am_i':
                    out = await describe_location(client, position['lat'], position['lng'], lang)
                elif b['name'] == 'find_nearest_place':
                    out = await find_nearest(client, position['lat'], position['lng'],
                                             str(b['input']['query']), lang)
                elif destination:
                    out = await check_route(client, position, previous, destination, route)
                else:
                    out = {'error': 'no destination'}
            except Exception as e:
                out = {'error': str(e)}
            results.append({'type': 'tool_result', 'tool_use_id': b['id'],
                            'content': json.dumps(out, ensure_ascii=False)})
        convo.append({'role': 'user', 'content': results})

    raise RuntimeError('Guardian did not finish')
