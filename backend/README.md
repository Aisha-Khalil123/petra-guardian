# Petra Guardian — Part 2: Backend

## Folder layout

```
petra-guardian/
  backend/
    main.py            FastAPI server, WebSocket hub, endpoints
    rules.py           risk scoring, debounce, state machine, dispatch gate
    db.py              SQLite storage
    selftest.py        exercises everything without a browser
    requirements.txt
    model.keras        <- drop here in Part 3
    labels.json        <- drop here in Part 3
    guardian.db        created automatically
  web/                 <- Parts 3, 5, 6 land here
```

## Setup (once)

```bash
cd petra-guardian/backend
python -m venv .venv
.venv\Scripts\activate          # Windows
# source .venv/bin/activate     # macOS / Linux / WSL
pip install -r requirements.txt
```

## Run

```bash
uvicorn main:app --reload --host 0.0.0.0 --port 8000
```

- Interactive API docs: http://localhost:8000/docs
- Health check: http://localhost:8000/health

`--reload` restarts the server whenever you save a file.
`--host 0.0.0.0` lets phones on the same wifi reach it.

## Verify

In a second terminal, with the server running:

```bash
python selftest.py
```

Every line is a real request. You should see the risk score climb, the
illegal state transition rejected with 409, and the dispatch gate refuse
the high-wind case.

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| GET  | `/health` | server up, model loaded? |
| POST | `/trips` | start a trip |
| GET  | `/trips` | active trips, highest risk first |
| GET  | `/trips/{id}/events` | full event log |
| POST | `/event/{id}` | record any event |
| POST | `/frame/{id}` | classify a camera frame (Part 3) |
| POST | `/trips/{id}/state` | move the state machine |
| POST | `/gate/{id}` | evaluate the dispatch gate |
| POST | `/gate/{id}/confirm` | human approval of dispatch |
| GET/POST | `/config` | read or live-tune the weights |
| POST | `/reset` | wipe everything before a demo |
| WS   | `/ws/{role}` | role is dashboard, driver or rider |

## Demo reset

Before each run:

```bash
curl -X POST http://localhost:8000/reset
```

## Notes

- The model is loaded lazily. Until `model.keras` exists, `/frame` returns
  503 and everything else works normally.
- `/frame` emits one event per continuous episode, not one per frame.
- `requires_human_confirm` is hardcoded True in `rules.evaluate_gate`. No
  code path can bypass operator approval.
- Illegal state transitions are logged as events before being rejected, so
  attempts to break the system appear in the incident record.
