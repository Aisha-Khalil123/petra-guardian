"""Find a user agent Wikimedia accepts.

Their policy wants: AppName/version (contact URL or email)
Put a real email in CONTACT below before running.
"""

import asyncio, httpx

CONTACT = 'abk9854@gmail.com'          # <-- put your real email here

AGENTS = {
    'with email':
        f'PetraGuardian/1.0 ({CONTACT})',
    'with url + email':
        f'PetraGuardian/1.0 (https://github.com/yourname/petra-guardian; {CONTACT})',
    'library suffix':
        f'PetraGuardian/1.0 ({CONTACT}) python-httpx/0.28',
    'wikipedia-api style':
        f'PetraGuardian (https://github.com/yourname/petra-guardian; {CONTACT}) '
        f'python-requests/2.32',
}

URL = 'https://en.wikipedia.org/api/rest_v1/page/summary/Aqaba'


async def main():
    if CONTACT == 'dania@example.com':
        print('Edit CONTACT at the top of this file first.\n')
        return

    async with httpx.AsyncClient(timeout=20, follow_redirects=True) as c:
        for label, ua in AGENTS.items():
            try:
                r = await c.get(URL, headers={'User-Agent': ua})
                if r.status_code == 200:
                    extract = r.json().get('extract', '')[:90]
                    print(f'  OK   {label:22s} -> {extract}...')
                else:
                    print(f'  {r.status_code}  {label:22s} -> {r.text[:90]}')
            except Exception as e:
                print(f'  ERR  {label:22s} -> {type(e).__name__}')

    print('\nIf all four are 403, the block is on this network, not the agent.')
    print('Open https://en.wikipedia.org/wiki/Aqaba in your browser to check.\n')


asyncio.run(main())
