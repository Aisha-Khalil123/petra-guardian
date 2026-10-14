"""What does Wikipedia actually reply? Prints raw status and body."""

import asyncio, httpx

UA_MINE = 'PetraGuardian/1.0 (safety companion MVP)'
UA_BROWSER = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
              '(KHTML, like Gecko) Chrome/131.0 Safari/537.36')

URLS = [
    ('REST summary', 'https://en.wikipedia.org/api/rest_v1/page/summary/Aqaba'),
    ('Action API',   'https://en.wikipedia.org/w/api.php?action=query&format=json&prop=extracts&exintro&explaintext&titles=Aqaba'),
    ('plain page',   'https://en.wikipedia.org/wiki/Aqaba'),
]


async def main():
    async with httpx.AsyncClient(timeout=20, follow_redirects=True) as c:
        for ua_name, ua in [('my UA', UA_MINE), ('browser UA', UA_BROWSER), ('no UA', None)]:
            print(f'\n=== {ua_name} ===')
            headers = {'User-Agent': ua} if ua else {}
            for label, url in URLS:
                try:
                    r = await c.get(url, headers=headers)
                    body = r.text[:160].replace('\n', ' ')
                    print(f'  {label:14s} {r.status_code}  {body}')
                except Exception as e:
                    print(f'  {label:14s} EXCEPTION  {type(e).__name__}: {e}')


asyncio.run(main())
