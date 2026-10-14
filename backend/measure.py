"""Measure the model on your own footage, not on the dataset.

Put your recordings in backend/clips/, named after what they show:

    clips/safe_driving.mp4
    clips/phone_use.mp4
    clips/drinking.mp4
    clips/reaching_behind.mp4
    clips/safe_driving_night.mp4      (a second take is fine, see below)

Then:

    python measure.py

The name before the first underscore group must match a label in labels.json.
Anything after a dash is ignored, so phone_use-night.mp4 and
phone_use-day.mp4 both count as phone_use.

What it reports, per clip:
  frames        how many were sampled, at the same 5 fps the driver page uses
  correct       share of frames the model got right
  confident     share above the 0.75 threshold the backend uses
  latched       whether the 6-of-10 debounce ever raised the right state
  time          how long that took from the first frame
  false raises  how many times it raised something else

The last two columns are the ones that matter. A false raise on the safe
clip is the expensive kind of mistake.
"""

import os, sys, glob, json, time
import numpy as np

CLIPS   = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'clips')
MODEL   = os.getenv('PG_MODEL', 'model.keras')
FPS     = 5          # matches the driver page
BUF     = 10         # matches rules.BUFFER_LEN
ON      = 6          # matches rules.DEBOUNCE_ON
MINCONF = 0.75       # matches rules.MIN_CONF


# Windows can come from a file instead of the filename. Put this beside the
# clips as clips/segments.json:
#
#   {
#     "drinking.MOV":   [[4, 9], [21, 26]],
#     "phone_use.MOV":  [[3, 12]],
#     "safe_driving.MOV": []
#   }
#
# An empty list means the whole clip is the thing. A clip not listed is
# treated the same way. The filename form still works and wins if both are
# given, so you can mix the two.
SEGMENTS = {}


def load_segments():
    global SEGMENTS
    path = os.path.join(CLIPS, 'segments.json')
    if not os.path.exists(path):
        return
    try:
        raw = json.load(open(path))
    except Exception as e:
        print(f'  clips/segments.json could not be read: {e}')
        return
    for name, windows in raw.items():
        if not windows:
            SEGMENTS[name] = None
        else:
            SEGMENTS[name] = [(float(a), float(b)) for a, b in windows]
    print(f'  clips/segments.json: windows for {len(SEGMENTS)} clip(s)')


def parse_name(path):
    """Label, and optionally when the action actually happens.

        drinking.mov           the whole clip is drinking
        drinking@4-9.mov       only seconds 4 to 9 are drinking
        drinking@4-9,14-18.mov two windows
        phone_use-night@2-11   a dash still separates a take name

    Outside a window the clip counts as safe driving, which is what a
    recording really contains: reaching for the bottle, drinking, putting it
    down, and ordinary driving in between.
    """
    stem = os.path.basename(path).rsplit('.', 1)[0]
    windows = None
    if '@' in stem:
        stem, spec = stem.split('@', 1)
        windows = []
        for part in spec.split(','):
            a, _, b = part.partition('-')
            try:
                windows.append((float(a), float(b)))
            except ValueError:
                pass
        windows = windows or None
    if windows is None:
        windows = SEGMENTS.get(os.path.basename(path))
    return stem.split('-')[0], windows


def label_of(path):
    return parse_name(path)[0]


def truth_at(second, expected, windows):
    """What should the model be seeing at this moment?"""
    if windows is None:
        return expected
    return expected if any(a <= second <= b for a, b in windows) else 'safe_driving'


def debounce(buf):
    if len(buf) < BUF:
        return None
    for cls in set(c for c, _ in buf):
        if cls == 'safe_driving':
            continue
        if sum(1 for c, cf in buf if c == cls and cf >= MINCONF) >= ON:
            return cls
    return None


def run(model, labels, path):
    import cv2
    expected, windows = parse_name(path)

    cap = cv2.VideoCapture(path)
    fps = cap.get(cv2.CAP_PROP_FPS) or 30
    step = max(1, int(round(fps / FPS)))

    frames, i = [], 0
    while True:
        ok, fr = cap.read()
        if not ok:
            break
        if i % step == 0:
            frames.append(cv2.cvtColor(cv2.resize(fr, (224, 224)), cv2.COLOR_BGR2RGB))
        i += 1
    cap.release()

    if not frames:
        return None

    probs = model.predict(np.array(frames, dtype='float32'),
                          batch_size=32, verbose=0)
    preds = [labels[int(p.argmax())] for p in probs]
    confs = [float(p.max()) for p in probs]

    buf, latched_at, false_raises, raised_now = [], None, 0, None
    for n, (c, cf) in enumerate(zip(preds, confs)):
        buf.append((c, cf))
        if len(buf) > BUF:
            buf.pop(0)
        r = debounce(buf)
        if r != raised_now:
            at = n / FPS
            if r and truth_at(at, expected, windows) == 'safe_driving':
                false_raises += 1           # raised while nothing was happening
            if r == expected and latched_at is None:
                latched_at = at
            raised_now = r

    truth = [truth_at(n / FPS, expected, windows) for n in range(len(preds))]
    correct = sum(1 for c, t in zip(preds, truth) if c == t) / len(preds)
    confident = sum(1 for cf in confs if cf >= MINCONF) / len(confs)

    # What the system actually acts on is distracted or not. Calling drinking
    # "phone use" is a wrong label but the right decision; calling safe
    # driving anything at all is the expensive mistake.
    binary = sum(1 for c, t in zip(preds, truth)
                 if (c != 'safe_driving') == (t != 'safe_driving')) / len(preds)

    # what it said instead, when it was wrong
    wrong = {}
    for c, t in zip(preds, truth):
        if c != t:
            wrong[c] = wrong.get(c, 0) + 1
    confused = sorted(wrong.items(), key=lambda x: -x[1])[:2]

    return {
        'clip': os.path.basename(path), 'expected': expected,
        'frames': len(preds), 'correct': correct, 'confident': confident,
        'latched': latched_at, 'false_raises': false_raises,
        'binary': binary, 'preds': preds, 'confs': confs,
        'truth': truth, 'windows': windows,
        'mean_conf': sum(confs) / len(confs),
        'confused': confused,
    }


def main():
    if not os.path.isdir(CLIPS):
        print(f'\n  Make a folder: {CLIPS}')
        print('  Put your recordings in it, named after what they show.\n')
        sys.exit(1)

    paths = sorted(sum([glob.glob(os.path.join(CLIPS, e))
                        for e in ('*.mp4', '*.MOV', '*.mov', '*.avi', '*.mkv',
                                  '*.webm', '*.MP4')], []))
    paths = sorted({os.path.normcase(p): p for p in paths}.values())
    if not paths:
        print(f'\n  No video files in {CLIPS}\n')
        sys.exit(1)

    if not os.path.exists(MODEL):
        print(f'\n  {MODEL} not found. Copy it from Drive into backend/.\n')
        sys.exit(1)

    load_segments()

    print('\n  loading the model...')
    import tensorflow as tf
    model = tf.keras.models.load_model(MODEL)
    labels = json.load(open('labels.json'))

    bad = [p for p in paths if label_of(p) not in labels]
    if bad:
        print(f'\n  These filenames do not match a label in labels.json:')
        for p in bad:
            print(f'    {os.path.basename(p)}  ->  {label_of(p)}')
        print(f'  Labels are: {", ".join(labels)}\n')
        sys.exit(1)

    rows = []
    for p in paths:
        print(f'  {os.path.basename(p)} ...', end='', flush=True)
        r = run(model, labels, p)
        print(' done' if r else ' no frames read')
        if r:
            rows.append(r)

    print(f'\n{"clip":26s}{"frames":>7}{"exact":>7}{"distracted?":>13}'
          f'{"confident":>11}{"latched":>9}{"false":>7}')
    print('  ' + '-' * 78)
    for r in rows:
        latched = f'{r["latched"]:.1f}s' if r['latched'] is not None else 'no'
        if r['expected'] == 'safe_driving':
            latched = '—'
        print(f'  {r["clip"][:24]:26s}{r["frames"]:>7}{r["correct"]:>6.0%}'
              f'{r["binary"]:>13.0%}{r["confident"]:>11.0%}'
              f'{latched:>9}{r["false_raises"]:>7}')

    windowed = [r['clip'] for r in rows if r['windows']]
    if windowed:
        print(f'\n  action windows used for: {", ".join(windowed)}')
    missing = [r['clip'] for r in rows
               if not r['windows'] and r['expected'] != 'safe_driving']
    if missing:
        print(f'  whole clip treated as the action: {", ".join(missing)}')
        print('  (that counts the reach and the put-down as mistakes)')

    print('\n  what it said when it was wrong')
    for r in rows:
        if r['confused']:
            s = ', '.join(f'{c} {n}x' for c, n in r['confused'])
            print(f'    {r["clip"][:26]:28s} {s}')

    safe = [r for r in rows if r['expected'] == 'safe_driving']
    acted = [r for r in rows if r['expected'] != 'safe_driving']
    total_false = sum(r['false_raises'] for r in rows)
    safe_false = sum(r['false_raises'] for r in safe)

    print('\n  for the slide')
    if acted:
        hit = [r for r in acted if r['latched'] is not None]
        print(f'    raised the right state in {len(hit)} of {len(acted)} distraction clips')
        if hit:
            print(f'    median time to raise: '
                  f'{sorted(r["latched"] for r in hit)[len(hit)//2]:.1f}s')
    if safe:
        mins = sum(r['frames'] for r in safe) / FPS / 60
        print(f'    false raises on {mins:.1f} min of safe driving: {safe_false}')
    print(f'    false raises overall: {total_false}')
    print(f'    exact-label accuracy across all clips: '
          f'{sum(r["correct"]*r["frames"] for r in rows)/sum(r["frames"] for r in rows):.0%}')
    print(f'    distracted-or-not accuracy: '
          f'{sum(r["binary"]*r["frames"] for r in rows)/sum(r["frames"] for r in rows):.0%}')

    sweep(rows)
    print()


def sweep(rows):
    """Would a stricter rule quieten it, and what would that cost?

    Replays every clip through different debounce settings. The useful
    setting is the one that silences the safe clip while still raising the
    distraction clips quickly.
    """
    print('\n  if the debounce were stricter')
    print(f'    {"rule":14s}{"false raises":>14}{"clips raised":>14}{"median time":>14}')
    print('    ' + '-' * 54)

    for on, conf in ((6, 0.75), (6, 0.85), (7, 0.75), (7, 0.85), (8, 0.85)):
        false_total, latched, times = 0, 0, []
        for r in rows:
            buf, raised_now, first = [], None, None
            for n, (c, cf) in enumerate(zip(r['preds'], r['confs'])):
                buf.append((c, cf))
                if len(buf) > BUF:
                    buf.pop(0)
                got = None
                if len(buf) == BUF:
                    for cls in set(x for x, _ in buf):
                        if cls == 'safe_driving':
                            continue
                        if sum(1 for x, y in buf if x == cls and y >= conf) >= on:
                            got = cls
                            break
                if got != raised_now:
                    if got and r['truth'][n] == 'safe_driving':
                        false_total += 1
                    if got == r['expected'] and first is None:
                        first = n / FPS
                    raised_now = got
            if r['expected'] != 'safe_driving' and first is not None:
                latched += 1
                times.append(first)
        n_act = sum(1 for r in rows if r['expected'] != 'safe_driving')
        med = f'{sorted(times)[len(times)//2]:.1f}s' if times else '—'
        star = '  <-- current' if (on, conf) == (ON, MINCONF) else ''
        print(f'    {f"{on} of 10 @ {conf}":14s}{false_total:>14}'
              f'{f"{latched}/{n_act}":>14}{med:>14}{star}')


main()
