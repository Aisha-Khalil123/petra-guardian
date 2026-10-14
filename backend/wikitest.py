"""Test the Wikipedia grounding on its own. No Claude, no Google, no cost.

    python wikitest.py                       a spread of Jordanian areas
    python wikitest.py "Jabal Amman"         one area

Shows whether an article was found, and why it was rejected if not.
"""

import sys, asyncio, httpx
from dotenv import load_dotenv
load_dotenv()

import rider, db

if not rider.wiki_ready():
    print('\nWIKI_CONTACT is not set in backend/.env — Wikipedia will refuse '
          'every request.\nAdd a line like:  WIKI_CONTACT=you@example.com\n')
    sys.exit(1)

DEFAULTS = ['Jabal Amman', "Jabal Al Qala'a", 'Al Madinah', 'Zahran',
            'Wadi Al-Seer', 'Abu Nseir', 'Al-Jubeiha', 'Sweileh',
            'Ein Al-Basha', 'Aqaba', 'Umm Uthainah Al Gharbi']


async def main():
    names = sys.argv[1:] or DEFAULTS
    db.conn.execute("DELETE FROM api_cache WHERE key LIKE 'wiki:%'")
    db.conn.commit()

    async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
        for name in names:
            bg = await rider.get_area_background(client, name)
            if bg.get('found'):
                print(f'\n  FOUND  {name}')
                print(f'         article: {bg["title"]}')
                print(f'         {bg["summary"][:190]}...')
            else:
                print(f'\n  none   {name}')
                # say why: did any title resolve at all?
                for title in (f'{name}, Jordan', f'{name}, Amman', name):
                    r = await client.get(
                        f'https://en.wikipedia.org/api/rest_v1/page/summary/'
                        + title.replace(' ', '_'), headers=rider.WIKI_HEADERS)
                    if r.status_code < 400:
                        j = r.json()
                        why = ('disambiguation' if j.get('type') == 'disambiguation'
                               else 'no extract' if not j.get('extract')
                               else 'not about Jordan')
                        print(f'         "{title}" exists but rejected: {why}')
                        break
                else:
                    print('         no article under any title tried')

    print()

asyncio.run(main())
