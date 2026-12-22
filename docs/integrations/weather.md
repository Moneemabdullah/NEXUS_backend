# Weather (Open-Meteo)

NEXUS reads current conditions and daily forecasts from [Open-Meteo](https://open-meteo.com/).
Open-Meteo needs **no API key and no account**, and it is independent of the Google
connection. Weather appears in `GET /api/v1/weather/*`, in the daily context
(`GET /api/v1/context/daily`), in the Telegram `/today` command and in the assistant's
`get_weather` tool.

Status: implemented and covered by mocked tests. Live Open-Meteo calls were verified
locally on 2026-12-22.

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `WEATHER_DEFAULT_LOCATION` | unset | Location used when a request gives none. A place name (`Dhaka`), resolved with Open-Meteo geocoding (first match, English names), or `latitude,longitude` in decimal degrees (`23.8103,90.4125`, latitude −90..90, longitude −180..180). Unset → requests without `location` fail with `422 invalid_location`, and the daily context shows "Weather unavailable: no location configured". |
| `WEATHER_TIMEZONE` | `DEFAULT_TIMEZONE` | IANA timezone for forecast days and local times (validated at startup). |
| `WEATHER_CACHE_MINUTES` | `30` | How long a forecast is served from cache (1–1440). |
| `WEATHER_API_TIMEOUT_SECONDS` | `8` | Total timeout per Open-Meteo call (max 30; connect ≤ 5 s). |

Location names are at most 100 characters. Coordinates skip geocoding entirely, and their
`location.name` is the text as given (e.g. `"23.8103,90.4125"`). A name with several
matches (e.g. a common city name) resolves to Open-Meteo's first result. Use coordinates if
that is the wrong place.

**Tip:** Open-Meteo's geocoder may not know every spelling. In live testing it found no
match for "Cumilla" but found "Comilla". If a name gives `422 invalid_location`, try another
spelling, or use `lat,lon`, which always works.

Times in responses carry the forecast timezone's offset. `daily[].date` is a local date in
that timezone.

## Caching

Responses are cached in the `weather_cache` table, which every serverless instance shares
(no in-memory cache). The table holds no user data.

| Entry | Cache key | Fresh for | When Open-Meteo fails |
| --- | --- | --- | --- |
| Geocoding result | `geocode:<SHA-256 of the lowercased name>` | 30 days | the expired entry is used |
| Forecast | `forecast:<SHA-256 of "<lat 4dp>,<lon 4dp>">:<timezone>:<days>` | `WEATHER_CACHE_MINUTES` | the expired entry is served with `stale: true` |

Cache keys never hold the place name or coordinates in plaintext. Rows expired for more than
a day are deleted after each Google sync (with the deadline refresh).

- `GET /weather/current` is a 1-day forecast, so its cache entry is separate from multi-day
  forecasts.
- **Stale fallback:** if Open-Meteo times out, returns a non-200 status or malformed JSON,
  and an older forecast for the same key exists, that forecast is returned with
  `"stale": true` (and its original `fetched_at`). Without any cached copy, the request
  fails with `504 external_timeout` or `502 external_service_error`. A place name with no
  geocoding match is `422 invalid_location`.
- Missing fields in Open-Meteo's response become `null`; values are never invented.

## Endpoints

Both require normal authentication (`Authorization: Bearer <API_AUTH_SECRET>`, server side)
and answer `Cache-Control: no-store`. See [api.md](../api.md#weather) for the full shape.

| Method | Path | Query | Returns |
| --- | --- | --- | --- |
| GET | `/api/v1/weather/current` | `location` (optional) | Current conditions + today |
| GET | `/api/v1/weather/forecast` | `location` (optional), `days` 1–16 (default 7) | Current conditions + `days` daily entries |

Example response (abridged):

```json
{
  "source": "open-meteo",
  "location": {"name": "Dhaka", "latitude": 23.7104, "longitude": 90.4074,
               "timezone": "Asia/Dhaka", "country": "Bangladesh"},
  "current": {"time": "2026-12-22T12:30:00+06:00", "temperature_c": 24.1,
              "apparent_temperature_c": 24.8, "precipitation_mm": 0.0, "weather_code": 1,
              "condition": "Mainly clear", "wind_speed_kmh": 7.2, "is_day": true},
  "daily": [{"date": "2026-12-22", "temperature_max_c": 26.0, "temperature_min_c": 15.2,
             "precipitation_probability_max": 5, "precipitation_sum_mm": 0.0,
             "weather_code": 1, "condition": "Mainly clear",
             "sunrise": "2026-12-22T06:38:00+06:00", "sunset": "2026-12-22T17:17:00+06:00"}],
  "fetched_at": "2026-12-22T06:30:00Z",
  "stale": false
}
```

`condition` is the description of the WMO weather code (e.g. "Light rain").

## Use elsewhere

- **Daily context** fetches enough forecast days to cover the requested date (today up to
  15 days ahead). It adds the note "High chance of rain (N%) — take an umbrella" when that
  day's precipitation probability is ≥ 60%, and "Weather data may be out of date" when the
  forecast is stale. A weather failure never fails the daily context: `weather` becomes
  `null` with a note.
- **`get_weather` tool**: `location` (optional) and `days` 1–7 (default 3). Its
  `source_status.open_meteo.freshness` is `stale` when the cached fallback was used.
- **`GET /context/sync-status`** reports `open_meteo` as `fresh` when
  `WEATHER_DEFAULT_LOCATION` is set and `not_connected` otherwise. That is a configuration
  check, not a live probe.

## Testing

```bash
export NEXUS=http://localhost:8000      # or https://your-nexus-domain
curl -sS -H "Authorization: Bearer $API_AUTH_SECRET" "$NEXUS/api/v1/weather/current"
curl -sS -G -H "Authorization: Bearer $API_AUTH_SECRET" "$NEXUS/api/v1/weather/forecast" \
  --data-urlencode "location=23.8103,90.4125" --data-urlencode "days=3"
```

Calling the same URL twice within `WEATHER_CACHE_MINUTES` returns the same `fetched_at`
(served from cache). Automated tests (`tests/test_weather.py`) mock Open-Meteo and never touch
the network.

## Privacy

Only the location name or coordinates, the timezone and the requested fields are sent to
Open-Meteo, with a generic `User-Agent`. No user identifiers are sent. Logs carry the
operation and status code only.
