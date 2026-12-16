"""Constants for the SHMÚ open-data client."""

from __future__ import annotations

from typing import Final

BASE_URL: Final = "https://opendata.shmu.sk"

#: Directory holding per-day folders of 5-minute automatic-station snapshots.
OBSERVATIONS_PATH: Final = "/meteorology/climate/now/data"

#: Directory holding per-day folders of 5-minute rain-gauge snapshots. A
#: second, complementary observation network to :data:`OBSERVATIONS_PATH`:
#: ~190 gauges keyed by ``ind_zra`` (disjoint from the ``ind_kli`` stations),
#: carrying only a 1-minute precipitation sum and a 2 m temperature. Same
#: envelope and 5-minute cadence; ~70 KB per file.
PRECIPITATION_PATH: Final = "/meteorology/precipitation/now/data"

#: Directory holding per-day / per-issuance folders of CAP 1.2 alert XML.
WARNINGS_PATH: Final = "/meteorology/weather/alerts/cap"

#: ALADIN 4.5 km NWP tree: ``<this>/YYYYMMDD/HHHH/al-grib_sk_NNN-…-nwp-.grb``.
#: Runs at 00/06/12/18 UTC; forecast hours 000-102 (one GRIB2 file each).
FORECAST_PATH: Final = "/meteorology/weather/nwp/aladin/sk/4.5km"

#: Radar composite tree: ``<this>/<product>/YYYYMMDD/T_PA?V22_C_LZIB_<ts>.hdf``
#: (ODIM_H5). A new national composite every 5 minutes; ~32 days retained.
RADAR_PATH: Final = "/meteorology/weather/radar/composite/skcomp"

#: Default composite: column-maximum reflectivity — the standard "is it
#: raining / where are the storms" radar picture. ``cappi2km`` is the other
#: reflectivity product; both decode identically (ODIM quantity ``DBZH``).
DEFAULT_RADAR_PRODUCT: Final = "zmax"

#: How many consecutive 5-minute frames the radar loop keeps — the animation
#: that lets you watch precipitation move. 12 frames ≈ the **last hour**. The
#: steady-state cost is unchanged (only the one new frame is fetched each
#: poll); this only bounds the one-time backfill on the first poll and the
#: in-memory buffer.
RADAR_LOOP_FRAMES: Final = 12

#: Forecast hours to fetch per run: every hour to +102 h (the model's horizon).
#: Each file holds only its own hour's precipitation, so a skipped file is rain
#: missing from the daily total. 103 files (~17 MB) for a 00 UTC run and 73
#: for the others, once per run — *not* per observation poll. Trimmed if a run
#: does not publish the full set.
FORECAST_HOURS: Final = tuple(range(103))

#: Shortest run we will use. Only the **00 UTC** run publishes out to +102 h;
#: the 06/12/18 UTC runs stop at +72 h (verified 2026-08-26 across the full
#: 32-day retention). Demanding +102 h therefore rejected three runs in four
#: and pinned the forecast to one refresh a day, up to 24 h stale. Accepting
#: +72 h lets every run be used; the caller merges successive runs, so the
#: longer 00 UTC horizon is still what sets the daily forecast's reach.
MIN_FORECAST_HOURS: Final = 72

DEFAULT_TIMEOUT: Final = 30.0

#: Extra attempts after the server closes a connection before a complete
#: response arrived. Apache drops idle keep-alive connections after 5 s
#: (verified 2026-10-15), so a request can cross that close in flight; aiohttp
#: resends a GET only once, and in production that resend hung up too. A
#: connection can also be reset while it is still opening, and aiohttp never
#: resends after that. A GET is idempotent, so sending it again is safe (RFC
#: 9112 §9.3.1). Kept small: a server that keeps hanging up is down, and the
#: caller's fallback applies.
#: Each attempt has its own ``DEFAULT_TIMEOUT``, so a URL's worst case is
#: three timeouts — accepted, as a hang-up normally arrives within a second.
DISCONNECT_RETRIES: Final = 2

#: Identifies this client to SHMÚ (they log client IPs for abuse protection;
#: a clear UA is courteous and aids their operations).
USER_AGENT: Final = "shmu-opendata (+https://github.com/vaind/ha-shmu)"
