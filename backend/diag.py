"""Check that your preset routes point where you think they do.

    python diag.py                 verify every preset in routes.json
    python diag.py 31.95 35.91     verify one coordinate

Prints the district name the area guide will use, plus every address
component Google returned, so you can see why.
"""

import os, sys, json, asyncio, httpx
from dotenv import load_dotenv
load_dotenv()

import rider

KEY = os.getenv('GOOGLE_MAPS_API_KEY', '')


async def inspect(client, label, lat, lng):
    print(f'\n{label}')
    print(f'  {lat}, {lng}')

    url = (f'https://maps.googleapis.com/maps/api/geocode/json'
           f'?latlng={lat},{lng}&language=en&key={KEY}')
    r = await client.get(url)
    j = r.json()

    if j.get('status') != 'OK':
        print(f'  FAILED: {j.get("status")} {j.get("error_message", "")}')
        return

    print(f'  Google says: {j["results"][0].get("formatted_address")}')

    by_type = {}
    for res in j.get('results', []):
        for comp in res.get('address_components', []):
            for kind in comp.get('types', []):
                by_type.setdefault(kind, comp['long_name'])

    print('  components the guide looks for:')
    found = False
    for kind in rider.AREA_TYPES:
        if kind in by_type:
            mark = '->' if not found else '  '
            print(f'    {mark} {kind:32s} {by_type[kind]}')
            found = True
    if not found:
        print('    none — the area guide will skip this point')

    area = await rider.reverse_geocode_area(client, lat, lng)
    print(f'  AREA USED: {area or "(none)"}')


async def main():
    if not KEY:
        print('GOOGLE_MAPS_API_KEY is not set — check backend/.env')
        return

    async with httpx.AsyncClient(timeout=20) as client:
        if len(sys.argv) == 3:
            await inspect(client, 'coordinate', float(sys.argv[1]), float(sys.argv[2]))
            return

        presets = json.load(open('routes.json'))
        for p in presets:
            print(f'\n=== {p["id"]} — {p["label"]} ===')
            await inspect(client, 'pickup:  ' + p['pickup']['address'],
                          p['pickup']['lat'], p['pickup']['lng'])
            await inspect(client, 'dropoff: ' + p['dropoff']['address'],
                          p['dropoff']['lat'], p['dropoff']['lng'])

    print('\nIf a point is in the wrong place, open Google Maps, right-click')
    print('the spot you want, copy the coordinates, and edit routes.json.\n')


asyncio.run(main())
