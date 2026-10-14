/* Driver portraits, drawn rather than photographed.
 *
 * A demo must not put a real person's face on a fictional driver record, and
 * stock photographs of strangers labelled as "your driver" are the same
 * problem wearing a better suit. These are flat illustrations built in SVG:
 * no files to load, no network, nothing to break when the wifi does.
 *
 * In production this is replaced by the photo Petra Ride already holds from
 * driver onboarding — which is the point of showing a face at all.
 */

const FACES = {
  'd-ahmad':  { skin: '#C08552', hair: '#241812', beard: true  },
  'd-rania':  { skin: '#D5A271', hair: '#241812', hijab: '#4E7184' },
  'd-omar':   { skin: '#A2693C', hair: '#1C120C', tache: true },
  'd-yousef': { skin: '#DCAE83', hair: '#38261A' },
  'd-laila':  { skin: '#CE9A6B', hair: '#1C120C', bun: true },
};

const FALLBACK = { skin: '#C08552', hair: '#241812' };

function avatarSvg(driverId, size = 46) {
  const f = FACES[driverId] || FALLBACK;
  const shoulder = f.hijab || '#1B2F5C';

  const hijab = f.hijab
    ? `<path d="M32 8c-12 0-18 9-18 21 0 9 4 15 9 18l-3 9h24l-3-9c5-3 9-9 9-18 0-12-6-21-18-21z" fill="${f.hijab}"/>`
    : '';

  // The hijab frames the face, so the face sits a little lower and narrower.
  const face = f.hijab
    ? `<ellipse cx="32" cy="31" rx="10.5" ry="13" fill="${f.skin}"/>`
    : `<ellipse cx="32" cy="30" rx="12" ry="14" fill="${f.skin}"/>`;

  const bun = f.bun
    ? `<circle cx="32" cy="13" r="5" fill="${f.hair}"/>`
    : '';

  const hair = f.hijab ? '' :
    `<path d="M20 27c0-9 5-15 12-15s12 6 12 15c-1-5-5-7-12-7s-11 2-12 7z" fill="${f.hair}"/>`;

  const beard = f.beard
    ? `<path d="M20 31c0 10 6 15 12 15s12-5 12-15c0 6-5 9-12 9s-12-3-12-9z" fill="${f.hair}"/>`
    : '';

  const tache = f.tache
    ? `<path d="M28 34.5q4-2 8 0" stroke="${f.hair}" stroke-width="2.4"
             fill="none" stroke-linecap="round"/>`
    : '';

  return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"
       width="${size}" height="${size}" role="img" aria-label="Driver portrait">
  <circle cx="32" cy="32" r="32" fill="#102248"/>
  <path d="M12 64c0-10 9-16 20-16s20 6 20 16z" fill="${shoulder}"/>
  ${bun}${hijab}${face}${hair}${beard}
  <ellipse cx="27" cy="30" rx="1.7" ry="2.1" fill="#2B1C14"/>
  <ellipse cx="37" cy="30" rx="1.7" ry="2.1" fill="#2B1C14"/>
  <path d="M24.4 25.6q2.6-1.6 5.2 0" stroke="${f.hair}" stroke-width="1.6"
        fill="none" stroke-linecap="round"/>
  <path d="M34.4 25.6q2.6-1.6 5.2 0" stroke="${f.hair}" stroke-width="1.6"
        fill="none" stroke-linecap="round"/>
  ${tache}
  <path d="M29 37q3 2.4 6 0" stroke="#8B5A3C" stroke-width="1.5"
        fill="none" stroke-linecap="round"/>
</svg>`;
}
