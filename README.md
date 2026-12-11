# nightscout-mcp

A read-only [MCP](https://modelcontextprotocol.io) server for a
[Nightscout](https://nightscout.github.io) site, built for AI agents: compact
columnar output, time-weighted glucose metrics, insulin totals with basal
integration, loop history, therapy-profile history, and full access to history
(up to 400 days per call, with no hidden default window).

It cannot write anything. There are no write tools, the HTTP client has only a
GET method, and a test fails if any code sends another verb.

> The numbers this server returns describe what happened. They are not dosing
> advice. Talk to your care team before changing therapy settings.

## Tools

| Tool | What it answers |
|---|---|
| `get_current` | Glucose now (trend, 5-min delta, age), loop state, active override / temp target / temp basal / profile, pump reservoir and battery, site/sensor/insulin ages |
| `get_glucose` | Readings for a range, de-duplicated across uploaders, auto-resampled to fit `max_rows` (resampled rows keep min/max so lows don't disappear) |
| `get_glucose_stats` | Coverage, mean, median, SD, CV, GMI, consensus bands (TBR/TIR/TAR, tight range), level 1/2 low episodes, grouped by day/week/month/weekday/hour of day |
| `get_agp` | Ambulatory glucose profile percentiles by time of day |
| `get_glucose_events` | Low and high episodes (consensus definitions) with carbs and bolus context |
| `get_treatments` | Treatments normalized across Trio, Loop, AAPS and tconnectsync into one row shape |
| `get_insulin_summary` | Manual bolus, SMB, basal (integrated from temp basals), TDD, carbs per day/week/month |
| `get_daily_summary` | One row per day joining glucose, insulin and carbs, for correlating with other daily data |
| `get_loop_history` | IOB, COB, eventual BG, sensitivity ratio, enactments, loop uptime, gaps and failures |
| `get_profile` | Active therapy schedules (Profile Switch percentage and timeshift applied) and a diff history of changes |
| `compare_periods` | Two periods side by side with deltas |
| `get_server_status` | Version, units, thresholds, data extent per collection, recent uploaders |
| `query` | Raw documents, limited to the fields you name |

All tools take local-time inputs such as `now`, `today`, `yesterday`, `-3h`,
`-7d`, `-12w`, `2026-11-01` or `2026-11-01T06:30`. Outputs are local time at
minute precision, with the zone in `meta.tz`. Every reply has a `meta` block
with the range, units, counts, coverage and warnings (data gaps, multiple
uploaders, resampling, truncation).

### Definitions

- Bands follow the international consensus on CGM metrics: very low < 54 mg/dL,
  low 54-69, in range 70-180, high 181-250, very high > 250, plus 70-140 as
  time in tight range.
- Stats are weighted by time. Each reading covers the time until the next one,
  capped at 6 minutes (or 1.2 x the typical interval), so gaps count as missing
  data instead of repeating the last value.
- GMI = 3.31 + 0.02392 x mean mg/dL, reported only for at least 14 days with at
  least 70% CGM coverage.
- Low episodes: level 1 below 70, level 2 below 54, starting after 15 minutes
  below and ending after 15 minutes back above. High episodes default to above
  250 for 2 hours.
- Days, weeks and hours are local, including on DST-change days.
- With several CGM uploaders, the one with most readings (or
  `prefer_device`) is used and the others only fill its gaps.
- Basal delivered = temp basal rates where one ran, 0 while suspended, and the
  scheduled basal otherwise. A group is marked `basal_estimated` when over 20%
  of its time relied on the scheduled basal.

## Configuration

| Variable | Default | |
|---|---|---|
| `NIGHTSCOUT_URL` | (required) | Base URL of the site |
| `NIGHTSCOUT_TOKEN` | none | Access token for a subject with a read-only role (Admin Tools > Subjects, role `readable`). Exchanged for a JWT; sent only as a Bearer header. Without it, requests are anonymous |
| `TZ` | `America/New_York` | Zone for local days and output times |
| `NIGHTSCOUT_UNITS` | the site's setting | `mg/dL` or `mmol/L` |
| `NIGHTSCOUT_PREFER_DEVICE` | none | CGM device name (substring) to prefer when several upload |
| `MCP_TRANSPORT` | `http` | `http` (streamable HTTP at `/mcp`) or `stdio` |
| `MCP_HOST`, `MCP_PORT` | `0.0.0.0`, `8080` | |
| `MCP_ALLOWED_HOSTS` | none | Comma-separated Host header values to accept (DNS-rebinding protection) |
| `LOG_LEVEL` | `INFO` | |

The server never logs glucose values, query strings, the token or the JWT.
`GET /healthz` returns `ok`.

## Running

```sh
pip install .
NIGHTSCOUT_URL=https://your-site.example NIGHTSCOUT_TOKEN=... nightscout-mcp
```

For a local client over stdio, set `MCP_TRANSPORT=stdio`.

Or with Docker. GitHub Actions builds `ghcr.io/jwoglom/nightscout-mcp/nightscout-mcp`
on every push to main (tags `main` and `sha-<short>`) and on `v*` tags:

```sh
docker run --rm -p 8080:8080 \
  -e NIGHTSCOUT_URL=https://your-site.example -e NIGHTSCOUT_TOKEN=... \
  -e MCP_ALLOWED_HOSTS=localhost:8080 \
  ghcr.io/jwoglom/nightscout-mcp/nightscout-mcp:main
```

## Development

```sh
pip install -e ".[test]"
pytest
```

Tests use only synthetic data generated in `tests/conftest.py`, including a
two-uploader day, data gaps and the November DST change. Please don't add real
Nightscout data to this repository.

## Caching

Whole local days that ended more than 48 hours ago are cached in memory
(entries and treatments up to 800 days, devicestatus up to 31 days), so
repeated analyses over the same months don't hit Nightscout again. Status and
profiles are cached for 10 minutes.
