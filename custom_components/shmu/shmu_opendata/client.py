"""Async client for the SHMÚ open-data file server.

The server is a static Apache index with no API, so each request first reads a
small directory listing to discover the newest file. Bodies are only the
~350 KB observation snapshot or the small CAP XML set.

SHMÚ logs client IPs for abuse protection and the exact rate limit is
undocumented, so the client is deliberately polite: pass the previous snapshot
back in and, when the newest file has not changed, the large body is **not**
re-downloaded — only the tiny listing is read.
"""

from __future__ import annotations

import asyncio
import logging
import re
import ssl
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiohttp

from .const import (
    BASE_URL,
    DEFAULT_RADAR_PRODUCT,
    DEFAULT_TIMEOUT,
    DISCONNECT_RETRIES,
    FORECAST_HOURS,
    FORECAST_PATH,
    MIN_FORECAST_HOURS,
    OBSERVATIONS_PATH,
    PRECIPITATION_PATH,
    RADAR_LOOP_FRAMES,
    RADAR_PATH,
    USER_AGENT,
    WARNINGS_PATH,
)
from .exceptions import ShmuConnectionError, ShmuDataError
from .forecast import ForecastStep, grid_index, parse_forecast
from .models import GaugeObservation, Observation, Warning
from .odim import read_odim
from .parsers import (
    list_directory,
    parse_cap_alert,
    parse_gauge_observations,
    parse_observations,
)
from .radar import (
    MAP_OVERLAY,
    STATION_VIEW,
    LocalEcho,
    RadarImage,
    encode_apng,
    local_echo,
    render_composite,
)
from .website import WEBSITE_URL, WebCondition, parse_current_conditions

_LOGGER = logging.getLogger(__name__)

_DAY_DIR_RE = re.compile(r"^\d{8}/$")
_ISSUANCE_DIR_RE = re.compile(r"^\d{4}/$")
_OBS_FILE_RE = re.compile(r"^aws1min .*\.json$")
_GAUGE_FILE_RE = re.compile(r"^aps1min .*\.json$")
_CAP_FILE_RE = re.compile(r"^[^/]+\.cap\.xml$")
_FCAST_FILE_RE = re.compile(r"^al-grib_sk_(\d{3})-(\d{8})-(\d{4})-nwp-\.grb$")
_RADAR_FILE_RE = re.compile(r"^T_PA[A-Z]V22_C_LZIB_(\d{14})\.hdf$")


@dataclass(frozen=True, slots=True)
class ObservationSnapshot:
    """Latest observations plus the source file they were parsed from.

    ``published_at`` is the file's server ``Last-Modified`` time (UTC), used
    by the coordinator to auto-tune how long after the 5-minute grid boundary
    it should poll. ``None`` if the server omitted/garbled the header.
    """

    observations: dict[int, Observation]
    source: str
    fetched_at: datetime
    published_at: datetime | None


@dataclass(frozen=True, slots=True)
class GaugeSnapshot:
    """Latest rain-gauge readings plus the source file they came from.

    Deliberately carries no ``published_at``: the coordinator's poll offset is
    auto-tuned from the ``aws1min`` feed alone, and mixing in a second feed's
    publish lag would skew that tuning for no benefit.
    """

    observations: dict[int, GaugeObservation]
    source: str
    fetched_at: datetime


@dataclass(frozen=True, slots=True)
class WarningsSnapshot:
    """All warnings from the latest written CAP issuance, plus its source folder.

    ``files`` maps each CAP file read from ``source`` to its alert, or to
    ``None`` when it did not parse, so a later poll fetches only the files that
    are new since. ``pending_source`` is a newer issuance that the last poll
    found still being written, and ``pending_files`` the files it listed then
    (see :meth:`ShmuClient.async_get_warnings`).
    """

    warnings: list[Warning]
    source: str
    fetched_at: datetime
    files: Mapping[str, Warning | None] = field(default_factory=dict)
    pending_source: str | None = None
    pending_files: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class WebConditionsSnapshot:
    """Per-station qualitative conditions scraped from the SHMÚ website.

    This is the supplementary, swappable condition source (see
    :mod:`shmu_opendata.website`); numeric data never comes from here.
    """

    conditions: dict[int, WebCondition]
    fetched_at: datetime


@dataclass(frozen=True, slots=True)
class ForecastSnapshot:
    """An ALADIN model run decoded at the configured location.

    ``run`` is the model reference time (UTC); ``source`` is the run folder
    path. Together with ``forecast_hours`` — the hours actually decoded — it
    forms the cache identity: a *published* file never changes, so an
    unchanged pair means the (large) GRIB2 set need not be re-downloaded.
    The hours are part of that identity because a run may be picked up while
    still publishing; when it later reaches further, the longer set is a
    different snapshot and is re-read. ``grid_point`` is the projected ALADIN
    cell ``(i, j)`` for the location, surfaced for diagnostics provenance.

    ``steps`` may be a *merged* series spanning several runs once the caller
    combines successive snapshots; ``run``/``source``/``forecast_hours``
    always describe the newest contributing run, and each step carries its
    own originating run.
    """

    steps: list[ForecastStep]
    run: datetime
    source: str
    forecast_hours: tuple[int, ...]
    grid_point: tuple[int, int]
    fetched_at: datetime


@dataclass(frozen=True, slots=True)
class RadarFrame:
    """One decoded radar composite in the loop buffer, in both renderings.

    ``image`` is the station-centred picture (see
    :data:`~shmu_opendata.radar.STATION_VIEW`) and ``map_image`` the bare,
    full-coverage raster for a map card
    (:data:`~shmu_opendata.radar.MAP_OVERLAY`). Both come from **one** decode
    of the same file, so the pair costs an extra render, not an extra fetch.

    ``source`` is the ODIM file path. A published frame never changes, so its
    path is a stable cache identity: the next poll reuses this frame instead
    of re-fetching and re-rendering the ~0.3 MB HDF5. ``valid_at`` is the
    frame's nominal UTC time parsed from the filename; frames are ordered by
    it (oldest→newest).

    ``echo`` is the strongest echo within ~1 km of the ``echo_at`` point the
    frame was fetched for (see :func:`~shmu_opendata.radar.local_echo`), taken
    from the same decode — the "is it precipitating there" observation the
    condition ladder uses. ``None`` when the radar does not cover that point.
    """

    image: RadarImage
    map_image: RadarImage
    source: str
    valid_at: datetime
    echo: LocalEcho | None


@dataclass(frozen=True, slots=True)
class RadarSnapshot:
    """The recent ODIM composites: the newest frame plus a short loop.

    ``image``/``source``/``valid_at`` describe the **newest** frame — the
    still picture and the "is it raining" ``max_dbz`` signal. ``frames`` is
    the rolling buffer of the last :data:`RADAR_LOOP_FRAMES` composites
    (oldest→newest) and ``loop_png`` is them spliced into one animated PNG so
    the precipitation's movement is visible at a glance. Frame identity by
    ``source`` means a poll re-fetches only the one newly published composite
    and reuses the rest.

    ``map_image`` and ``map_loop_png`` are the same newest frame and the same
    buffer rendered for a **map overlay** instead: full national coverage at
    native resolution, undecorated and geo-referenced. They exist so a map
    card can zoom and pan the radar, which a picture cropped and shrunk for a
    fixed-size card cannot support.
    """

    image: RadarImage
    map_image: RadarImage
    product: str
    source: str
    valid_at: datetime
    fetched_at: datetime
    frames: tuple[RadarFrame, ...]
    loop_png: bytes
    map_loop_png: bytes


#: Stamp format for a frame's ``valid_at`` — unambiguous, fixed-width, and
#: covered by the renderer's tiny digit font (no locale letters needed).
_LABEL_FMT = "%Y-%m-%d %H:%M"


def _frame_label(valid_at: datetime, tz: str | None) -> str:
    """``valid_at`` formatted for the baked-in stamp, in the HA-configured
    zone.

    ``tz`` is an IANA name; an unknown/empty one falls back to UTC so the
    picture still carries a (correct, if not local) time rather than failing.
    """
    zone: ZoneInfo | None = None
    if tz:
        try:
            zone = ZoneInfo(tz)
        except ZoneInfoNotFoundError, ValueError:
            zone = None
    return valid_at.astimezone(zone or UTC).strftime(_LABEL_FMT)


def _render_frame(
    payload: bytes,
    latitude: float,
    longitude: float,
    label: str,
    echo_at: tuple[float, float],
) -> tuple[RadarImage, RadarImage, LocalEcho | None]:
    """Decode one composite once: render both pictures, sample the local echo.

    The pictures are centred on ``(latitude, longitude)``; the echo is taken
    at ``echo_at`` (latitude, longitude), which may be a different point.

    Pure CPU and the heaviest step of a radar poll (the native-resolution map
    render dominates), so :meth:`ShmuClient.async_get_radar` runs it in a
    worker thread rather than on the event loop.
    """
    composite = read_odim(payload)
    return (
        render_composite(
            composite, latitude, longitude, style=STATION_VIEW, label=label
        ),
        render_composite(composite, latitude, longitude, style=MAP_OVERLAY),
        local_echo(composite, *echo_at),
    )


def _radar_snapshot(frames: Sequence[RadarFrame], product: str) -> RadarSnapshot:
    """Assemble a :class:`RadarSnapshot` from buffered frames (oldest→newest).

    Shared by the client and the test doubles so the snapshot shape stays in
    one place.
    """
    newest = frames[-1]
    return RadarSnapshot(
        image=newest.image,
        map_image=newest.map_image,
        product=product,
        source=newest.source,
        valid_at=newest.valid_at,
        fetched_at=datetime.now(UTC),
        frames=tuple(frames),
        loop_png=encode_apng([f.image for f in frames]),
        # No step markers on the map loop: they are drawn in pixel space, so
        # over a map they would land in a corner of the terrain and stretch
        # with the zoom (see `encode_apng`).
        map_loop_png=encode_apng([f.map_image for f in frames], progress=False),
    )


def _is_hang_up(err: aiohttp.ClientError) -> bool:
    """Whether the server closed the connection before answering the request."""
    if isinstance(err, aiohttp.ClientConnectorError):
        return isinstance(err.os_error, ConnectionResetError)
    return isinstance(err, aiohttp.ServerDisconnectedError)


class ShmuClient:
    """Reads observations and weather warnings from opendata.shmu.sk."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        ssl_context: ssl.SSLContext | None = None,
        base_url: str = BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        """Create a client.

        ``ssl_context`` (see :func:`shmu_opendata.create_ssl_context`) is
        applied per request, so a shared/default ``session`` can be reused
        without giving it a custom connector. SHMÚ omits a TLS intermediate,
        so without it requests fail verification.
        """
        self._session = session
        # aiohttp's ssl= default is True (normal verification); fall back to
        # that when no custom context is supplied.
        self._ssl: ssl.SSLContext | bool = (
            ssl_context if ssl_context is not None else True
        )
        self._base_url = base_url.rstrip("/")
        self._timeout = aiohttp.ClientTimeout(total=timeout)

    async def _request(self, url: str) -> tuple[bytes, datetime | None]:
        """Fetch ``url``; return its body and parsed ``Last-Modified`` (UTC).

        Only a server that hung up without answering is retried (see
        :func:`_is_hang_up`): a GET is idempotent, so resending it is safe.
        Everything else — timeouts, refused connections, error statuses, a
        body cut short — fails at once and is left to the caller's
        keep-previous fallback.
        """
        attempt = 1
        while True:
            try:
                body, last_modified = await self._request_once(url)
                break
            except aiohttp.ClientError as err:
                if attempt > DISCONNECT_RETRIES or not _is_hang_up(err):
                    raise ShmuConnectionError(f"Failed to fetch {url}: {err}") from err
                _LOGGER.debug(
                    "%s closed without answering: %s (attempt %d of %d), retrying",
                    url,
                    err,
                    attempt,
                    DISCONNECT_RETRIES + 1,
                )
                attempt += 1
            except TimeoutError as err:
                raise ShmuConnectionError(f"Timed out fetching {url}") from err

        published_at: datetime | None = None
        if last_modified:
            try:
                published_at = parsedate_to_datetime(last_modified).astimezone(UTC)
            except TypeError, ValueError:
                published_at = None
        return body, published_at

    async def _request_once(self, url: str) -> tuple[bytes, str | None]:
        """One GET of ``url``: its body and raw ``Last-Modified`` header."""
        async with self._session.get(
            url,
            timeout=self._timeout,
            headers={"User-Agent": USER_AGENT},
            ssl=self._ssl,
        ) as response:
            response.raise_for_status()
            return await response.read(), response.headers.get("Last-Modified")

    async def _get_url(self, url: str) -> bytes:
        body, _ = await self._request(url)
        return body

    async def _get(self, path: str) -> bytes:
        return await self._get_url(f"{self._base_url}{path}")

    async def _list(self, path: str) -> list[str]:
        html = (await self._get(f"{path}/")).decode("iso-8859-1")
        return list_directory(html)

    async def _latest_entry(self, path: str, pattern: re.Pattern[str]) -> str:
        """Return the lexicographically newest matching entry under ``path``.

        SHMÚ names day folders ``YYYYMMDD/``, issuance folders ``HHMM/`` and
        snapshot files with an embedded ISO timestamp, so lexical max == newest.
        """
        entries = [e for e in await self._list(path) if pattern.match(e)]
        if not entries:
            raise ShmuDataError(f"No entries matching {pattern.pattern!r} in {path}")
        return max(entries)

    async def _latest_dated_file(
        self, path: str, pattern: re.Pattern[str]
    ) -> tuple[str, str]:
        """Return ``(day_path, filename)`` of the newest file under ``path``.

        Walks day folders newest-first and returns the first that actually
        contains a matching snapshot. SHMÚ creates the new ``YYYYMMDD/`` folder
        at local midnight (Slovak wall time, so 22:00 or 23:00 UTC; the file
        names are local time too) slightly before the day's first 5-minute
        file lands; without this fallback that gap would raise
        ``ShmuDataError`` once a day.

        Shared by the observation and rain-gauge feeds, which have the same
        ``YYYYMMDD/`` layout and 5-minute cadence.
        """
        days = sorted(
            (e for e in await self._list(path) if _DAY_DIR_RE.match(e)),
            reverse=True,
        )
        if not days:
            raise ShmuDataError(f"No day folders in {path}")
        # Two folders is enough to bridge a midnight rollover; scanning more
        # would just mask a genuinely stalled feed.
        for day in days[:2]:
            day_path = f"{path}/{day.rstrip('/')}"
            files = [e for e in await self._list(day_path) if pattern.match(e)]
            if files:
                return day_path, max(files)
        raise ShmuDataError(
            f"No files matching {pattern.pattern!r} in the {len(days[:2])} newest "
            f"day folders under {path}"
        )

    async def async_get_observations(
        self, previous: ObservationSnapshot | None = None
    ) -> ObservationSnapshot:
        """Fetch the latest observation snapshot.

        If the newest snapshot file is the same one ``previous`` was parsed
        from, the large body is not re-downloaded and ``previous`` is returned.
        """
        day_path, filename = await self._latest_dated_file(
            OBSERVATIONS_PATH, _OBS_FILE_RE
        )
        source = f"{day_path}/{filename}"

        if previous is not None and previous.source == source:
            _LOGGER.debug("Observations unchanged (%s); using cache", source)
            return previous

        payload, published_at = await self._request(
            f"{self._base_url}{day_path}/{quote(filename)}"
        )
        observations = parse_observations(payload)
        _LOGGER.debug("Parsed %d stations from %s", len(observations), source)
        return ObservationSnapshot(
            observations=observations,
            source=source,
            fetched_at=datetime.now(UTC),
            published_at=published_at,
        )

    async def async_get_gauge_observations(
        self, previous: GaugeSnapshot | None = None
    ) -> GaugeSnapshot:
        """Fetch the latest rain-gauge snapshot.

        The ``aps1min`` network is disjoint from the ``aws1min`` stations and
        about three times denser, so it can report precipitation much closer
        to a given location. Same layout, cadence and identity-cache as
        :meth:`async_get_observations` — if the newest file is the one
        ``previous`` was parsed from, the body is not re-downloaded.
        """
        day_path, filename = await self._latest_dated_file(
            PRECIPITATION_PATH, _GAUGE_FILE_RE
        )
        source = f"{day_path}/{filename}"

        if previous is not None and previous.source == source:
            _LOGGER.debug("Gauge observations unchanged (%s); using cache", source)
            return previous

        payload = await self._get_url(f"{self._base_url}{day_path}/{quote(filename)}")
        observations = parse_gauge_observations(payload)
        _LOGGER.debug("Parsed %d rain gauges from %s", len(observations), source)
        return GaugeSnapshot(
            observations=observations,
            source=source,
            fetched_at=datetime.now(UTC),
        )

    async def async_get_warnings(
        self, previous: WarningsSnapshot | None = None
    ) -> WarningsSnapshot:
        """Fetch all warnings from the latest CAP issuance.

        Returns every parsed alert (no time/area filtering); callers decide
        what is active and relevant. Pass the ``previous`` snapshot back in:
        only the CAP files it has not read are downloaded.

        **SHMÚ writes an issuance over several minutes** (up to 5, verified
        2026-11-26), so a poll can list only part of it. We list the issuance
        we serve on every poll and read the files that appeared since. A newer
        issuance replaces it only once two polls in a row list the same files,
        and never while it lists none, so a half-written one never hides
        alerts still in force. Without
        alerts to keep serving, a new issuance is read at once instead.

        **Verified invariant (2026-05-17):** each ``HHMM/`` issuance folder
        republishes the *complete* set of currently-active alerts, not deltas
        — including multi-day warnings that originated on earlier days. So
        reading only the newest issuance of the newest day is sufficient. If
        SHMÚ ever switches to incremental issuances, still-active earlier
        alerts would wrongly disappear; the fix would then be to union recent
        issuances within the active window. Re-check as AGENTS.md describes
        if warnings behave oddly.

        **An empty CAP root means "nothing in force"** (verified 2026-10-13,
        when SHMÚ's warnings page showed level 0 in every region): once the
        last alert expires, old day folders are pruned and no empty issuance
        replaces them. That is a valid answer, not a fetch failure. Only a
        listing with no entries at all qualifies: entries that are not day
        folders mean the layout changed, and still raise.
        """
        entries = await self._list(WARNINGS_PATH)
        if not entries:
            _LOGGER.debug("CAP root %s is empty; no warnings", WARNINGS_PATH)
            return WarningsSnapshot(
                warnings=[], source=WARNINGS_PATH, fetched_at=datetime.now(UTC)
            )
        days = [e for e in entries if _DAY_DIR_RE.match(e)]
        if not days:
            raise ShmuDataError(
                f"No day folders among {len(entries)} entries in {WARNINGS_PATH}"
            )
        day = max(days)
        day_path = f"{WARNINGS_PATH}/{day.rstrip('/')}"
        issuance = await self._latest_entry(day_path, _ISSUANCE_DIR_RE)
        issuance_path = f"{day_path}/{issuance.rstrip('/')}"
        names = frozenset(
            e for e in await self._list(issuance_path) if _CAP_FILE_RE.match(e)
        )

        if previous is not None and previous.source == issuance_path:
            if names == previous.files.keys():
                _LOGGER.debug("Warnings unchanged (%s); using cache", issuance_path)
                return previous
            return await self._read_issuance(issuance_path, names, previous.files)

        # An empty listing never counts as written: SHMÚ marks calm with an
        # empty CAP root, so an empty issuance is one whose files are still due.
        if (
            previous is not None
            and previous.warnings
            and (
                not names
                or previous.pending_source != issuance_path
                or previous.pending_files != names
            )
        ):
            _LOGGER.debug(
                "Issuance %s may still be written (%d files so far); "
                "serving %s until its listing settles",
                issuance_path,
                len(names),
                previous.source,
            )
            return replace(previous, pending_source=issuance_path, pending_files=names)
        return await self._read_issuance(issuance_path, names, {})

    async def _read_issuance(
        self,
        issuance_path: str,
        names: frozenset[str],
        known: Mapping[str, Warning | None],
    ) -> WarningsSnapshot:
        """Read the CAP files ``names``, taking the ones in ``known`` from it."""
        files: dict[str, Warning | None] = {}
        for name in sorted(names):
            if name in known:
                files[name] = known[name]
                continue
            payload = await self._get(f"{issuance_path}/{quote(name)}")
            try:
                files[name] = parse_cap_alert(payload)
            except ShmuDataError as err:
                # One alert we cannot read or place must not sink the batch. We
                # keep its name, so it is not fetched and logged again every poll.
                _LOGGER.warning("Skipping CAP file %s: %s", name, err)
                files[name] = None
        warnings = [w for w in files.values() if w is not None]
        _LOGGER.debug(
            "Parsed %d warnings from %s (%d files new since the last poll)",
            len(warnings),
            issuance_path,
            len(names - known.keys()),
        )
        return WarningsSnapshot(
            warnings=warnings,
            source=issuance_path,
            fetched_at=datetime.now(UTC),
            files=files,
        )

    async def async_get_web_conditions(self) -> WebConditionsSnapshot:
        """Scrape per-station qualitative conditions from the SHMÚ website.

        Supplements the open-data feed, which lacks cloud cover. The page is
        small (~90 KB) and dynamic with no stable per-file identity, so it is
        fetched fresh each call; politeness comes from the caller's poll cadence.
        """
        html = (await self._get_url(WEBSITE_URL)).decode("utf-8", "replace")
        conditions = parse_current_conditions(html)
        _LOGGER.debug("Parsed website conditions for %d stations", len(conditions))
        return WebConditionsSnapshot(
            conditions=conditions,
            fetched_at=datetime.now(UTC),
        )

    async def async_get_forecast(
        self,
        latitude: float,
        longitude: float,
        *,
        forecast_hours: Sequence[int] = FORECAST_HOURS,
        previous: ForecastSnapshot | None = None,
    ) -> ForecastSnapshot:
        """Decode the newest usable ALADIN run at a location.

        Run discovery mirrors the observation pattern: only small directory
        listings are read each call; the large GRIB2 set is fetched solely
        when the chosen run's identity differs from ``previous``. A published
        file is immutable, so run folder plus decoded hours is a stable cache
        key. Newest two days are scanned to bridge a midnight rollover (same
        rationale as the observation walk).

        A run is used from its **contiguous leading run of published hours**,
        and only when that reaches at least ``MIN_FORECAST_HOURS``. Both halves
        matter:

        * *Contiguous* — each file holds only its own hour's precipitation, so
          a hole would silently drop that hour's rain from the day's total.
          The scan stops at the first missing hour rather than skipping over
          it.
        * *At least +72 h* — only the 00 UTC run reaches the full +102 h;
          requiring that rejected the other three runs outright. Taking the
          leading run also means a run still being published is usable as soon
          as it is deep enough, and is re-read when it reaches further (hence
          the hours in the cache identity).

        The decode runs in a worker thread: it is pure-Python work over every
        message of every hour-file, seconds per run even on a desktop, and on
        the event loop it would stall Home Assistant at every startup and every
        new model run.
        """
        wanted = sorted(set(forecast_hours))
        if not wanted:
            raise ShmuDataError("No forecast hours requested")
        target_hour = wanted[-1]
        # The floor is a statement about the *product* (only the 00 UTC run
        # goes past +72 h), so it cannot exceed what was actually asked for —
        # a caller wanting a short horizon still requires all of it.
        minimum_hour = min(MIN_FORECAST_HOURS, target_hour)

        days = sorted(
            (e for e in await self._list(FORECAST_PATH) if _DAY_DIR_RE.match(e)),
            reverse=True,
        )
        for day in days[:2]:
            day_dir = day.rstrip("/")
            day_path = f"{FORECAST_PATH}/{day_dir}"
            runs = sorted(
                (e for e in await self._list(day_path) if _ISSUANCE_DIR_RE.match(e)),
                reverse=True,
            )
            for run in runs:
                run_dir = run.rstrip("/")
                run_path = f"{day_path}/{run_dir}"
                available: dict[int, str] = {}
                for entry in await self._list(run_path):
                    match = _FCAST_FILE_RE.match(entry)
                    if match is not None:
                        available[int(match.group(1))] = entry
                usable: list[int] = []
                for hour in wanted:
                    if hour not in available:
                        break  # a hole would drop that hour's precipitation
                    usable.append(hour)
                if not usable or usable[-1] < minimum_hour:
                    # Too shallow to be worth using (or still publishing its
                    # first hours) — try an older run.
                    continue
                hours = tuple(usable)

                if (
                    previous is not None
                    and previous.source == run_path
                    and previous.forecast_hours == hours
                ):
                    _LOGGER.debug("Forecast run unchanged (%s); using cache", run_path)
                    return previous

                pairs: list[tuple[int, bytes]] = []
                for hour in usable:
                    payload = await self._get(f"{run_path}/{quote(available[hour])}")
                    pairs.append((hour, payload))

                run_dt = datetime.strptime(f"{day_dir}{run_dir}", "%Y%m%d%H%M").replace(
                    tzinfo=UTC
                )
                steps = await asyncio.get_running_loop().run_in_executor(
                    None, parse_forecast, pairs, latitude, longitude
                )
                _LOGGER.debug(
                    "Decoded %d forecast hours (through %03d) from %s",
                    len(pairs),
                    hours[-1],
                    run_path,
                )
                return ForecastSnapshot(
                    steps=steps,
                    run=run_dt,
                    source=run_path,
                    forecast_hours=hours,
                    grid_point=grid_index(latitude, longitude),
                    fetched_at=datetime.now(UTC),
                )
        raise ShmuDataError(
            f"No ALADIN run publishing the requested hours contiguously to at "
            f"least +{minimum_hour:03d} h (of {len(wanted)} requested, through "
            f"{target_hour:03d}) under {FORECAST_PATH}"
        )

    async def _recent_radar_files(
        self, product: str, count: int
    ) -> list[tuple[str, str, datetime]]:
        """The newest ``count`` frames as ``(day_path, filename, valid_at)``,
        oldest→newest.

        Walks day folders newest-first only until ``count`` frames are seen,
        so steady state reads just the top-level listing and the newest day
        folder. A loop that straddles midnight (or the brief post-midnight
        gap before the new ``YYYYMMDD/`` folder gets its first file) is filled
        from the previous day. The embedded timestamp is absolute, so the
        final sort by ``valid_at`` is chronological regardless of listing
        order.
        """
        product_path = f"{RADAR_PATH}/{product}"
        days = sorted(
            (e for e in await self._list(product_path) if _DAY_DIR_RE.match(e)),
            reverse=True,
        )
        if not days:
            raise ShmuDataError(f"No day folders in {product_path}")
        found: list[tuple[str, str, datetime]] = []
        for day in days:
            day_path = f"{product_path}/{day.rstrip('/')}"
            for entry in await self._list(day_path):
                match = _RADAR_FILE_RE.match(entry)
                if match is not None:
                    valid_at = datetime.strptime(
                        match.group(1), "%Y%m%d%H%M%S"
                    ).replace(tzinfo=UTC)
                    found.append((day_path, entry, valid_at))
            if len(found) >= count:
                break
        if not found:
            raise ShmuDataError(
                f"No radar files in the {len(days)} day folders under {product_path}"
            )
        found.sort(key=lambda f: f[2])
        return found[-count:]

    async def async_get_radar(
        self,
        latitude: float,
        longitude: float,
        *,
        product: str = DEFAULT_RADAR_PRODUCT,
        previous: RadarSnapshot | None = None,
        tz: str | None = None,
        echo_at: tuple[float, float] | None = None,
    ) -> RadarSnapshot:
        """Fetch the recent ODIM composites as a short loop.

        Each frame is rendered twice from a single decode — cropped to the
        station vicinity for a plain picture card, and whole-country at native
        resolution for a map overlay (see :class:`RadarFrame`). Both renders
        run in a worker thread: they are the poll's only heavy CPU work and
        would otherwise stall the event loop, most visibly on the first poll
        that backfills the whole buffer.

        Discovery reads only small directory listings. A frame's ~0.3 MB HDF5
        is downloaded and rendered **once**: a published frame is immutable,
        so any frame already in ``previous`` is reused untouched and only the
        newly published composite is fetched each poll (the same politeness
        model as :meth:`async_get_observations`). Just the first poll
        backfills up to :data:`RADAR_LOOP_FRAMES` frames. The crop is centred
        on ``(latitude, longitude)``; one config entry tracks one station, so
        the location, grid and crop box are constant across frames.

        ``tz`` is the IANA zone (``hass.config.time_zone``) the per-frame
        timestamp is stamped in; passing it stays inside stdlib ``zoneinfo``
        so the library keeps no Home Assistant coupling. A frame's label is
        baked in at render time and the frame is then immutable, so changing
        ``tz`` only affects frames rendered afterwards — the buffer rolls
        over within :data:`RADAR_LOOP_FRAMES` polls anyway.

        ``echo_at`` is the (latitude, longitude) whose local echo each frame
        records (:attr:`RadarFrame.echo`), defaulting to the crop centre. Like
        the crop, it is fixed for one config entry, so a reused frame's echo
        is still the one wanted.
        """
        if echo_at is None:
            echo_at = (latitude, longitude)
        wanted = await self._recent_radar_files(product, RADAR_LOOP_FRAMES)
        cached = {f.source: f for f in previous.frames} if previous else {}

        frames: list[RadarFrame] = []
        fetched = 0
        for day_path, filename, valid_at in wanted:
            source = f"{day_path}/{filename}"
            reused = cached.get(source)
            if reused is not None:
                frames.append(reused)
                continue
            payload = await self._get(f"{day_path}/{quote(filename)}")
            image, map_image, echo = await asyncio.get_running_loop().run_in_executor(
                None,
                _render_frame,
                payload,
                latitude,
                longitude,
                _frame_label(valid_at, tz),
                echo_at,
            )
            frames.append(
                RadarFrame(
                    image=image,
                    map_image=map_image,
                    source=source,
                    valid_at=valid_at,
                    echo=echo,
                )
            )
            fetched += 1

        if (
            previous is not None
            and len(frames) == len(previous.frames)
            and all(
                f.source == p.source
                for f, p in zip(frames, previous.frames, strict=True)
            )
        ):
            _LOGGER.debug("Radar loop unchanged (%d frames); using cache", len(frames))
            return previous

        _LOGGER.debug(
            "Radar loop: %d frames, %d newly fetched (newest %s)",
            len(frames),
            fetched,
            frames[-1].source,
        )
        return _radar_snapshot(frames, product)
