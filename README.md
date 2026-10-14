# Petra Guardian

An AI safety layer for ride-hailing, built as a prototype for the **Aqaba: Future Ride Experience** track at Jordan 2076. Placed second in the finals.

Built around one idea: a passenger shouldn't be the only one paying attention during a ride.

---

## What it does

Three views onto the same trip.

**Driver** — a phone on the dashboard watches the driver, not the road. A vision model classifies each frame (safe driving, phone use, drinking, reaching behind) and the system decides whether what it sees is worth acting on.

**Rider** — a live map, the planned route, the driver's name and face, and an in-ride assistant that can answer where we are, what's nearby, and whether the car is still on route. Each district the trip passes through gets a short written card.

**Operations** — a triaged queue instead of a complaint inbox. Live risk per trip, a timeline of everything that happened, and a 30-day record per driver.

---

## How it works

### Detection

MobileNetV3-Small, transfer-learned from ImageNet, four classes. Evaluated with a **subject-wise split** — the test set is six drivers the model has never seen, not unseen frames of the same people. That matters: a frame-level split would have reported a much higher number and meant nothing.

- 74.6% accuracy on unseen drivers
- 0.890 precision on `phone_use`
- runs at 5 fps

### Deciding when to care

A single frame is noise. Nothing is raised until **6 of the last 10 frames** clear 0.75 confidence — roughly 1.8 seconds of sustained behaviour.

From there, `rules.py` holds every threshold in the system:

- weighted events, decaying exponentially with a **120-second half-life** over a 300-second window
- four tiers: nominal, elevated, high, critical
- an explicit state machine — illegal transitions are logged and refused with a 409
- a dispatch gate that is a pure function, and always requires human confirmation

**The AI does not decide anything.** The model labels frames. The rules decide what happens.

### Telematics

Harsh braking, rapid acceleration, sharp cornering and speeding, each cross-checked against GPS so a pothole isn't logged as a brake. Route deviation fires at 500 m sustained for 15 seconds or three consecutive position reports.

### Driver record

`drivers.py` asks the opposite question to the live score: not "is this ride going badly" but "does this person drive like this often". Thirty-day window, **no decay**, normalised per trip so the busiest driver isn't automatically the worst. Bands: good, watch, coach, review.

### Rider intelligence

Two Claude agents with different jobs, different tools and different prompts:

- **Area agent** — writes the card for each district. Required to call Wikipedia and Google Places before writing a word. Cached per area and language, so the second trip through a district is free and works offline.
- **Ride Guardian** — the in-ride chat. Three tools, short answers, never invents a fact.

A keyword intent classifier runs **before** either agent. Escalation is decided by rules, never by the model.

---

## Running it

### You need

- Python 3.11+
- A webcam, for the live driver view
- Google Maps Platform and Anthropic API keys — **only** for the map, the route and the rider chat

The camera, the model, the detection, the scoring and the whole ops dashboard run with no keys at all.

### Setup

```bash
cd backend
python -m venv .venv
.venv\Scripts\Activate.ps1        # Windows
# source .venv/bin/activate       # macOS / Linux
pip install -r requirements.txt
```

Copy `.env.example` to `.env` and fill in your own keys:

```
GOOGLE_MAPS_API_KEY=        # server key — no referrer restriction
GOOGLE_MAPS_BROWSER_KEY=    # browser key — HTTP referrer restriction
ANTHROPIC_API_KEY=
```

The two Google keys are not interchangeable. The browser key is served to the page and needs a website restriction; the server key makes backend calls that carry no referrer and must not have one.

```bash
python -m uvicorn main:app --reload
```

Then open `http://localhost:8000`.

For remote access, or to use the camera from a phone, you need HTTPS — a tunnel works. Remember to add the tunnel URL to the browser key's website restrictions.

---

## What's real and what isn't

Stated plainly, because a prototype that oversells itself is worse than one that doesn't.

**Real:** the model and its evaluation, every threshold and rule, the state machine, the dispatch gate, the route deviation maths, the event store, the driver rating. 12 scenario tests, 9 of which assert that nothing is raised. 61 automated checks.

**Not yet:**

- The model runs server-side on CPU. In production it is quantized and runs on the phone, so camera frames never leave the device — which is also how Jordan's PDPL is satisfied by architecture rather than paperwork.
- Sensor readings are replayed from scenario files. The logic is real; the IMU feed is not.
- There is **no authentication anywhere**. This is a prototype.
- We have 42 seconds of safe-driving footage, so no false-alarm rate can be stated. Until it can, alerts should run in shadow mode.

---

## Layout

```
backend/
  main.py       FastAPI app, the record() funnel, WebSocket hub
  rules.py      every threshold, the state machine, the dispatch gate
  rider.py      maps, places, the two Claude agents, intent classifier
  drivers.py    30-day driver rating
  db.py         SQLite, append-only events table
web/
  rider.html    rider view
  driver.html   camera and live detection
  dashboard.html operations console
  avatars.js    driver portraits, drawn in SVG
```

---

## Team

**AmanTech** — Aisha Khalil, Noor Almosely, Layan Abu Sbeitan.

Second place, Jordan 2076 · Aqaba: Future Ride Experience track · in partnership with PetraRide.
