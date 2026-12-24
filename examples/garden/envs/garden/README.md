# garden

A toy environment with made-up rules and no data: one garden bed at `https://garden.example`. It shows how an
environment keeps time; [Writing an environment](../../../../docs/writing-an-environment.md) builds it step by step.

## What it serves

| request | answer |
|---|---|
| `GET /beds/1` | the bed at the request's time: `{"t", "planted": null}` before planting, else `{"t", "planted", "height_cm", "soil"}` |
| `POST /beds/1/plant` with the form field `seed` | plants the seed; planting counts as a watering |
| `POST /beds/1/water` | waters the bed |
| a second planting, or watering an empty bed | `409` with `{"error": ...}` |
| any other `POST` | `403`, refused by the runtime |
| the WebSocket `wss://garden.example/notices` | at the instant the soil turns dry, every socket open at that instant receives `{"t", "bed": 1, "notice": "needs water"}` |

## Rules

- The soil is `moist` for exactly two days after the last watering, and `dry` afterwards.
- The plant grows 2.0 cm for each day the soil is moist; `height_cm` is rounded to one decimal.
- `t` is the time of the request in UTC, to the second.
- Nothing is queued for a listener that was away.

## Data, span and modes

No data, so no source and no licence to name. The span starts at 2026-03-01T09:00:00Z and has no end: a shell on
the example world starts its clock there. Both modes are `authored`: the garden answers the same in `sim` and in
`real`.

## State

One append-only journal per agent, `<state dir>/<agent>/garden.jsonl`: each accepted planting or watering with its
time. The bed at any time is computed from the journal, so a restarted garden answers as before.

## Known limits

- One bed; the bed number in the path is fixed.
- The feed sends one kind of notice, and only to sockets open at the instant the soil turns dry.

## Tests

In process, with no Docker, from the repository's root:

```console
$ python -m pytest -q examples/garden/envs/garden/tests
```
