# England river level monitor

A late river reading can look current if a dashboard shows when it downloaded the file instead of when the gauge measured the water. This project keeps both times. It follows four real Environment Agency river gauges, stores readings in SQLite and shows how old each reading is when you open the dashboard.

This is a data monitoring demo, not a flood warning service. For safety decisions use the [official flood warnings service](https://check-for-flooding.service.gov.uk/).

## Run on a Mac

Use Git and Python 3.10 or later. If `python3 --version` is too old, install a current version from [python.org](https://www.python.org/downloads/macos/).

```sh
git clone https://github.com/haresh-karanam/england-river-level-monitor.git
cd england-river-level-monitor
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m streamlit run app.py
```

Streamlit prints the local address, usually `http://localhost:8501`. The dashboard starts with a **recorded sample** and does not call the Environment Agency. Select a gauge and a 12-, 24- or 48-hour window; the CSV download follows that selection.

To serve the same cache over HTTP instead of looking at it, see [Serve the cache over HTTP](#serve-the-cache-over-http).

To use current data, switch to **Live feed cache** and click **Fetch from the Environment Agency**. The button performs one fetch, with no account and no API key. The command below does the same refresh and prints a result for each gauge. It returns exit code 1 if any feed fails, but still saves the successful feeds.

```sh
python riverwatch.py
python -m unittest discover -s tests -v
```

## A real capture

The sample contains 768 official observations across four gauges, captured at **01:52:57 UTC on 25 December 2026**. The file records the exact source URL for each series. The table shows the latest reading that was available at capture time, not the most recent reading today.

| Gauge | River | Latest reading (UTC) | Stage (mASD) | Age at capture |
| --- | --- | --- | ---: | ---: |
| Kings Mill | Cherwell | 25 Dec 01:30 | 1.468 | 23 min |
| Oxford Botanical Gardens | Cherwell | 25 Dec 01:30 | 4.797 | 23 min |
| Bourton Dickler | Dikler | 25 Dec 01:15 | 0.180 | 38 min |
| Hemingford | Great Ouse | 24 Dec 21:00 | 0.202 | 4 hr 53 min |

Hemingford's feed request succeeded, but the latest reading was almost five hours old. That is why the dashboard reports data age separately from the last fetch result. `mASD` is metres above a gauge's local stage datum, so the absolute heights at different gauges should not be ranked or compared as though they share a zero point.

## What the pipeline does

- Requests the latest 192 readings for each selected stage measure. These are 15-minute series, but readings can arrive late or in batches. The dashboard is near-live on demand, not streaming, and the API has no guaranteed update or service interval.
- Checks the measure ID, timezone and value. Missing or invalid rows are counted; conflicts for the same timestamp fail that gauge's fetch rather than guessing which value to keep.
- Stores data by measure and observation timestamp. Repeating a refresh does not make duplicate rows. A source correction updates the matching row. A failed or empty response preserves past readings, and its result is recorded separately.
- Flags readings at least 18 hours old as **Delayed**. This is an example data-quality threshold, not an Environment Agency warning threshold. The chart breaks at missing measurements instead of drawing across gaps.

For an interview, try running the sample and then the live fetch. Explain why the timestamp in the HTTP response does not prove a gauge has reported recently, and why the gauge and timestamp form the SQLite key. The cache is local; this repo does not host a dashboard or schedule network requests. Avoid polling faster than the source's measurement cadence.

## Check for gaps in the feed

```sh
python coverage_report.py --hours 24
python coverage_report.py --hours 24 --db riverwatch.db
```

The first command uses the recorded sample and its capture time. The second reads an existing SQLite cache without changing it or making a network request. Both print JSON with observed and missing quarter-hour slots per gauge, plus contiguous missing intervals and whether each interval reaches the latest slot. The window ends on the most recent UTC quarter-hour at or before the report time. An observation at an unexpected time is counted separately rather than rounded into a slot.

In the recorded 24-hour window, Kings Mill had 95 of 96 slots and Hemingford had 77 of 96. Hemingford's missing slots formed a single tail from 21:15 UTC on 24 December to 01:45 UTC on 25 December, inclusive. A missing slot means the reading was absent when checked; the source can publish readings in batches, so this is not proof of a sensor outage or a flood warning. If your cache is new or covers less time than the report window, missing slots can also mean the cache has not collected that period.

Coverage update verified by the assistant on 26 December 2026 (Linux, Python 3.10.12): 21 offline tests, including six for the report.

## Serve the cache over HTTP

The dashboard is for a person looking at one gauge. `api.py` is the same data for anything else that needs it: a status page, a script, or a colleague's notebook. It reads the SQLite cache that `riverwatch.py` writes and never refreshes it, so a request cannot quietly change the numbers.

```sh
python riverwatch.py                      # fill the cache once
python -m uvicorn api:app --reload        # then serve it
```

`http://127.0.0.1:8000/docs` lists the endpoints with a built-in test form. Set `RIVERWATCH_DB` to serve a cache from another path.

| Endpoint | What it returns |
| --- | --- |
| `GET /health` | whether the cache can serve data, and how many gauges are configured |
| `GET /gauges` | latest reading, age, data status and last feed result for every gauge |
| `GET /gauges/{reference}` | the same for one gauge, e.g. `1491TH` |
| `GET /gauges/{reference}/readings?hours=24` | stored readings in the window, oldest first, in ISO UTC |
| `GET /gauges/{reference}/coverage?hours=24` | missing 15-minute slots for one gauge |
| `GET /coverage?hours=24` | missing 15-minute slots for all four |

`hours` is 1-48 and defaults to 24. Unknown stations return 404 and an out-of-range window returns 422. If the cache is missing or was never filled, `/health` still answers 200 with `"database": "missing"` so a monitoring check can tell "service down" from "no data yet", while the data endpoints return 503 with the command to run. `/health` reports the process, not the river: a 200 does not mean the readings are recent, which is why every gauge carries its own age.

Real run on 27 December 2026, after one fetch of the live feeds:

```
GET /health   -> {"status":"ok","database":"ready","gauges":4,"as_of_utc":"2026-12-27T14:07:52Z"}

1491TH | Kings Mill                | 2026-12-27T13:45:00Z | 1.432 | 0.38 h | Recent | ok
1490TH | Oxford Botanical Gardens  | 2026-12-27T13:45:00Z | 4.704 | 0.38 h | Recent | ok
1029TH | Bourton Dickler           | 2026-12-27T13:30:00Z | 0.187 | 0.63 h | Recent | ok
E21136 | Hemingford                | 2026-12-27T13:00:00Z | 0.195 | 1.13 h | Recent | ok

GET /gauges/1491TH/readings?hours=2 -> 7 readings, 12:15 to 13:45
GET /coverage?hours=24             -> 95, 95, 94 and 92 of 96 slots
GET /gauges/NOPE                   -> 404
GET /gauges/1491TH/readings?hours=49 -> 422
```

The cache file was byte-identical before and after those requests. This repo does not host the service: run it locally, and do not poll the Environment Agency faster than the readings change.

## Data and verification

This uses Environment Agency flood and river level data from the real-time data API (Beta), under the [Open Government Licence v3.0](https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/). See the [official API reference](https://environment.data.gov.uk/flood-monitoring/doc/reference) for measure definitions, update frequency and data limitations. The [recorded snapshot](sample/ea-river-stage.json) is real public data, not simulated. Tests that exercise edge cases use artificial inputs and run offline.

Built with AI assistance for a data portfolio. The assistant verified the live source fetch, the bundled sample, the dashboard and 15 offline tests on Linux with Python 3.10.12 on 25 December 2026, and the HTTP service with 31 offline tests on 27 December 2026. No Mac run.
