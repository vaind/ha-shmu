"""Single shared coordinator for all SHMÚ data.

One coordinator feeds the weather, sensor and binary_sensor platforms so the
upstream server is hit once per cycle regardless of how many entities exist.
Observations are the critical dataset; the supplementary website conditions
and the CAP warnings degrade gracefully (last good value is kept) rather than
making every entity unavailable when only one source hiccups.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from itertools import pairwise

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_LATITUDE, CONF_LONGITUDE, CONF_NAME
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    CONF_IND_KLI,
    CONF_LOCATION,
    CONF_LOCATION_MODE,
    CURRENT_FORECAST_TOLERANCE,
    DEFAULT_LOCATION_MODE,
    DOMAIN,
    LOCATION_MODE_CUSTOM,
    LOCATION_MODE_HASS,
    OBSERVATION_STALE_AFTER,
    POLL_INTERVAL_MINUTES,
    POLL_OFFSET_MAX_SECONDS,
    POLL_OFFSET_MIN_SECONDS,
    POLL_OFFSET_PAD_SECONDS,
    RADAR_ECHO_STALE_AFTER,
    WEB_CONDITIONS_STALE_AFTER,
)
from .shmu_opendata import (
    BORROW_RULES,
    ConditionResolution,
    ForecastSnapshot,
    ForecastStep,
    Gauge,
    GaugeObservation,
    GaugeSnapshot,
    LocalEcho,
    Observation,
    ObservationSnapshot,
    RadarFrame,
    RadarSnapshot,
    ShmuClient,
    ShmuConnectionError,
    ShmuDataError,
    SourcedReading,
    Station,
    Warning,
    WarningsSnapshot,
    WebConditionsSnapshot,
    borrow,
    explain_condition,
    get_station,
    nearest_gauge,
)

_LOGGER = logging.getLogger(__name__)


def _grid_floor(when: datetime, interval_minutes: int) -> datetime:
    """Return ``when`` rounded down to the N-minute grid boundary."""
    return when.replace(
        minute=when.minute - when.minute % interval_minutes,
        second=0,
        microsecond=0,
    )


def _next_grid_time(now: datetime, interval_minutes: int) -> datetime:
    """Return the next UTC time strictly after ``now`` on the N-minute grid."""
    return _grid_floor(now, interval_minutes) + timedelta(minutes=interval_minutes)


def _feed_now(snapshot: GaugeSnapshot | ObservationSnapshot) -> datetime | None:
    """The newest record anywhere in a snapshot, or ``None`` if it is empty.

    That feed's own notion of "now", against which
    :func:`_reading_is_current` measures each station.
    """
    if not snapshot.observations:
        return None
    return max(o.measured_at for o in snapshot.observations.values())


def _reading_is_current(
    observation: GaugeObservation | Observation,
    snapshot: GaugeSnapshot | ObservationSnapshot,
) -> bool:
    """Whether a station's newest record keeps up with the rest of its network.

    Used for the rain gauges and for the neighbouring stations a reading is
    borrowed from; the evidence below comes from the rain-gauge feed, the one
    seen to misbehave.

    The precipitation feed republishes backfill, so neither a gauge's presence
    in a snapshot nor its timestamp merely *advancing* proves it is still
    reporting: verified on the live archive, gauge 32100 was absent from every
    snapshot of 2026-08-11 and then published 73 rows at once whose newest was
    29 hours old — a run of records that advances minute by minute while being
    a day behind the network.

    So the reading is compared against the newest record anywhere in the same
    snapshot, which is that feed's own notion of "now", rather than against
    the wall clock. The relative test measures what actually goes wrong here,
    a gauge falling behind *its own network*, and holds regardless of the HA
    host's clock and of the zone `minuta` is stamped in, which SHMÚ has changed
    before (see AGENTS.md).

    It does not by itself catch the whole feed freezing: that is covered
    separately, by only counting a snapshot whose source path changed.

    The threshold separates cleanly in practice — sampled across the 32-day
    archive, 99.8% of gauge readings sit within 10 minutes of their snapshot's
    newest record, and the stragglers are hours behind.
    """
    feed_now = _feed_now(snapshot)
    return (
        feed_now is not None
        and feed_now - observation.measured_at <= OBSERVATION_STALE_AFTER
    )


#: Slack when comparing a step's accumulation window to the gap before it.
#: Both are whole hours (integer forecast hours, and windows the files state
#: in hours), so this only absorbs float noise — it is not a tolerance for
#: genuinely misaligned steps.
_TILING_TOLERANCE_H = 1e-6


def _accumulations_tile(steps: list[ForecastStep]) -> bool:
    """Whether each step's accumulation window meets its predecessor exactly.

    ``precipitation`` is an amount gathered over ``span_hours`` ending at
    ``time``. Within one run that always tiles, but a series merged from
    several runs only does so while every step's window equals the gap to the
    step before it. Where it does not, the overlap is counted twice in any
    daily total (or a hole is silently dropped) — so this is checked rather
    than assumed. The first step has no predecessor and is taken on trust,
    exactly as in a single-run series.
    """
    return all(
        abs((later.time - earlier.time).total_seconds() / 3600 - later.span_hours)
        <= _TILING_TOLERANCE_H
        for earlier, later in pairwise(steps)
    )


def _merge_forecast_runs(
    previous: ForecastSnapshot | None,
    current: ForecastSnapshot | None,
    day_start: datetime,
) -> ForecastSnapshot | None:
    """Fold the newest run into the running series, newest run winning.

    Two gaps make a single run insufficient, at opposite ends:

    * A run begins at its reference hour (00/06/12/18 UTC), so the newest run
      can start partway through the current local day. Left alone, today's
      summary would be computed from only the part of the day it covers — a
      low taken from mid-morning rather than the dawn minimum.
    * Only the **00 UTC** run reaches +102 h; the others stop at +72 h, which
      is short of the last local day's end. Using a newer short run on its own
      would therefore drop a whole day from the daily forecast (see
      ``weather._aggregate_daily``), trading a day for the freshness.

    Both disappear under one rule: keep a step per valid time, the newest run
    winning, so whatever the newest run does not cover survives from the
    previous snapshot — its earlier hours of today at the head, its longer
    reach at the tail. The result is then bounded to ``day_start`` (local
    midnight) onward, so past days age out as the day rolls. Every step stays
    model-sourced for the same fixed grid point; only its originating run
    differs, and each step records that. ``run``/``source`` keep identifying
    the newest contributing run.

    Merging is only sound while the merged steps' accumulation windows still
    tile (see :func:`_accumulations_tile`). That holds for SHMÚ's current
    product because every run is hourly and every file holds one hour of
    precipitation — an observation about today's product, not a guarantee.
    If it ever stops holding we opt out of the merge rather than serve
    double-counted rain, falling back to the newest run alone: always
    self-consistent, always the freshest data, at the cost of the extra day.
    The fallback is re-evaluated every cycle, so a return to tiling grids picks
    the merge back up on its own.
    """
    if current is None or not current.steps:
        return current

    if previous is None or previous is current:
        merged = list(current.steps)
    else:
        by_time = {step.time: step for step in previous.steps}
        by_time.update({step.time: step for step in current.steps})
        merged = list(by_time.values())
    # Chronological order is what makes "the gap to its predecessor" mean
    # anything, so sort here rather than inheriting a decoded run's ordering:
    # the tiling check below then holds whatever the caller hands in.
    merged.sort(key=lambda step: step.time)

    kept = [step for step in merged if step.time >= day_start]
    if _accumulations_tile(kept):
        return replace(current, steps=kept)

    _LOGGER.warning(
        "ALADIN steps from runs %s do not tile into a single series; using run "
        "%s alone. SHMÚ has likely changed the forecast-hour spacing — the "
        "merged series is dropped so daily precipitation cannot double-count.",
        ", ".join(sorted({s.run.isoformat() for s in kept})),
        current.run.isoformat(),
    )
    fallback = sorted(
        (step for step in current.steps if step.time >= day_start),
        key=lambda step: step.time,
    )
    return replace(current, steps=fallback)


@dataclass(slots=True)
class ShmuData:
    """Latest snapshots from every SHMÚ source."""

    observations: ObservationSnapshot
    warnings: WarningsSnapshot | None
    web_conditions: WebConditionsSnapshot | None
    forecast: ForecastSnapshot | None
    radar: RadarSnapshot | None
    #: Rain-gauge readings. ``None`` until the first successful fetch — it is
    #: a supplementary source, so the very first one may fail.
    gauge_observations: GaugeSnapshot | None

    def active_warnings_for(self, latitude: float, longitude: float) -> list[Warning]:
        """Active warnings whose area covers the point, worst severity first.

        Takes the *measurement location* (not the station) so warning
        relevance follows the configured point — they can differ once the user
        picks a custom location or their HA home.
        """
        now = dt_util.utcnow()
        return self._warnings_for(latitude, longitude, lambda w: w.is_active(now))

    def unexpired_warnings_for(
        self, latitude: float, longitude: float
    ) -> list[Warning]:
        """Warnings covering the point, in force or still to come, worst first.

        SHMÚ issues a warning ahead of its onset, so unlike
        :meth:`active_warnings_for` this keeps the ones not in force yet.
        """
        now = dt_util.utcnow()
        return self._warnings_for(
            latitude, longitude, lambda w: w.expires is None or now < w.expires
        )

    def _warnings_for(
        self, latitude: float, longitude: float, keep: Callable[[Warning], bool]
    ) -> list[Warning]:
        """Warnings that ``keep`` accepts and that cover the point, worst first."""
        if self.warnings is None:
            return []
        relevant = [
            w
            for w in self.warnings.warnings
            if keep(w) and w.covers(latitude, longitude)
        ]
        relevant.sort(key=lambda w: _SEVERITY_ORDER.get(w.severity, 0), reverse=True)
        return relevant

    def resolve_condition(
        self, station: Station, observation: Observation | None
    ) -> tuple[str | None, str]:
        """Resolve a station's HA condition and which source produced it.

        Single source of truth for the cross-source priority ladder (see
        :mod:`shmu_opendata.resolution`), shared by the weather entity and
        diagnostics so they cannot drift. ``observation`` is supplied by the
        caller (the coordinator's carried-forward reading) so the fallback
        survives a one-cycle station dropout. ``source`` is ``"website"``,
        ``"stav_poc"``, ``"radar"``, ``"aladin"`` or ``"unknown"``; the day/night
        ``sunny`` -> ``clear-night`` shift is a UI concern and stays in the
        weather entity.
        """
        resolution = self.explain_condition(station, observation)
        return resolution.condition, resolution.source

    def explain_condition(
        self, station: Station, observation: Observation | None
    ) -> ConditionResolution:
        """Full ladder evaluation (all candidates + winner) for diagnostics.

        Same inputs and resolver as :meth:`resolve_condition`; this returns the
        whole :class:`ConditionResolution` so a diagnostics dump can show why a
        condition won, not just the result.
        """
        now = dt_util.utcnow()
        web = (
            self.web_conditions.conditions.get(station.ind_kli)
            if self.web_conditions is not None and not self.web_conditions_ignored(now)
            else None
        )
        return explain_condition(
            web=web,
            weather_code=observation.weather_code if observation is not None else None,
            precipitation=(
                observation.precipitation if observation is not None else None
            ),
            forecast_step=self.current_forecast_step(now),
            radar_echo=self.current_radar_echo(now),
            temperature=observation.temperature if observation is not None else None,
            trust_precipitation_codes=not station.untrusted_precipitation_codes,
        )

    def current_radar_echo(self, now: datetime) -> LocalEcho | None:
        """The echo near the station in a current radar frame, or ``None``.

        Taken at the station (see ``_fetch``), from the newest frame, and only
        while that frame is within :data:`RADAR_ECHO_STALE_AFTER` of ``now``:
        a held frame from a radar that stopped updating must not veto or
        assert precipitation. ``None`` also when the frame does not cover the
        point.
        """
        if self.radar is None or not self.radar.frames:
            return None
        newest = self.radar.frames[-1]
        if now - newest.valid_at > RADAR_ECHO_STALE_AFTER:
            return None
        return newest.echo

    def web_conditions_ignored(self, now: datetime) -> bool:
        """Whether a held website scrape is too old to enter the ladder.

        A failed scrape keeps the previous snapshot, so ``fetched_at`` is the
        last time the page was actually read. Past
        :data:`WEB_CONDITIONS_STALE_AFTER` the scrape is left out and the
        ladder falls through to the open-data and model sources, as it does
        for a station the page does not list.
        """
        return (
            self.web_conditions is not None
            and now - self.web_conditions.fetched_at > WEB_CONDITIONS_STALE_AFTER
        )

    def current_forecast_step(self, now: datetime) -> ForecastStep | None:
        """ALADIN step standing in for the present, or ``None``.

        The hourly run gives a self-contained, cloud-aware condition for every
        hour — the gap-filler that keeps a blank website cloud column from
        surfacing as "unknown". Picks the step nearest ``now``; a run too stale
        to cover the present (no step within
        :data:`CURRENT_FORECAST_TOLERANCE`) contributes nothing.
        """
        if self.forecast is None or not self.forecast.steps:
            return None
        step = min(
            self.forecast.steps, key=lambda s: abs((s.time - now).total_seconds())
        )
        if abs(step.time - now) > CURRENT_FORECAST_TOLERANCE:
            return None
        return step


#: CAP severity ranked for "worst first" ordering / a sensor state.
_SEVERITY_ORDER = {
    "Minor": 1,
    "Moderate": 2,
    "Severe": 3,
    "Extreme": 4,
}


type ShmuConfigEntry = ConfigEntry[ShmuDataUpdateCoordinator]


class ShmuDataUpdateCoordinator(DataUpdateCoordinator[ShmuData]):
    """Fetches observations, website conditions and warnings together."""

    config_entry: ShmuConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ShmuConfigEntry,
        client: ShmuClient,
    ) -> None:
        """Initialise the coordinator.

        ``update_interval`` is left unset: polling is driven on the upstream
        UTC 5-minute grid by ``async_setup_entry`` instead of a fixed period,
        so we fetch each snapshot just after it is published rather than
        drifting behind it.
        """
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
        )
        self._client = client
        station = get_station(config_entry.data[CONF_IND_KLI])
        assert station is not None  # value comes from the fixed station list
        #: The configured station; platforms read this instead of re-resolving.
        self.station: Station = station
        #: Device/entry label. Falls back to the station name for entries
        #: created before the Name field existed (backward compatible).
        self.device_name: str = config_entry.data.get(CONF_NAME, station.name)
        #: Measurement-location mode (``station``/``hass``/``custom``) and the
        #: resolved point used for the forecast, radar crop and warnings. The
        #: observation lookup still uses the station's ``ind_kli``. A location
        #: change is applied by reloading the entry (see ``__init__.py``), so
        #: resolving once here is sufficient and keeps caches consistent.
        self.location_mode: str = config_entry.options.get(
            CONF_LOCATION_MODE, DEFAULT_LOCATION_MODE
        )
        self.location_latitude, self.location_longitude = self._resolve_location(
            hass, config_entry
        )
        #: The rain gauge nearest the *measurement location* — a second,
        #: denser SHMÚ network than the observation station (see
        #: :mod:`shmu_opendata.gauges`). Resolved once, like the location
        #: itself: an options change reloads the entry.
        self.gauge: Gauge = nearest_gauge(
            self.location_latitude, self.location_longitude
        )
        #: Tracks station-presence so we log only on transitions, not every poll.
        self._station_present = True
        #: Same, for the rain gauge — it drops out of snapshots more readily
        #: than a weather station, so a silent sensor must be diagnosable.
        self._gauge_present = True
        #: Labels of the supplementary feeds whose last fetch failed, so an
        #: outage is logged once on the way down and once on recovery (see
        #: ``_keep_previous``).
        self._failing_feeds: set[str] = set()
        #: Last reading we saw for the station and when we obtained it; served
        #: across one-cycle dropouts so entities don't flicker (see
        #: `observation`). Freshness is measured from acquisition time, not the
        #: reading's upstream timestamp.
        self._last_observation: Observation | None = None
        self._last_observation_at: datetime | None = None
        #: Source path of the newest observation snapshot we have actually
        #: seen; tells a new snapshot from a cache hit, exactly as
        #: ``_last_gauge_source`` does for the rain gauges.
        self._last_observation_source: str | None = None
        #: When the newest *new* observation snapshot was acquired. Neighbours'
        #: readings are only borrowed from a snapshot younger than
        #: ``OBSERVATION_STALE_AFTER``, so a stalled feed stops lending too.
        self._last_observation_snapshot_at: datetime | None = None
        #: Same carry-forward for the rain gauge. Updated only from a genuine
        #: gauge fetch (see ``_fetch``), never from a kept-previous snapshot —
        #: otherwise a total gauge-feed outage would refresh the acquisition
        #: time every cycle and the sensor would serve a frozen reading for
        #: ever instead of going unavailable.
        self._last_gauge_observation: GaugeObservation | None = None
        self._last_gauge_observation_at: datetime | None = None
        #: Source path of the newest gauge snapshot we have actually seen. The
        #: client returns the *previous* object when the newest file has not
        #: changed, and an unchanged file carries no new reading — so this is
        #: what distinguishes a new snapshot from a cache hit.
        self._last_gauge_source: str | None = None
        #: Recently observed publish lags (s) for offset auto-tuning.
        self._recent_lags: deque[float] = deque(maxlen=5)
        #: Update health, surfaced in diagnostics.
        self._last_success_at: datetime | None = None
        self._failures_since_success = 0
        #: Grid scheduling state.
        self._next_refresh_at: datetime | None = None
        #: Not named ``_unsub_refresh``: the base class keeps its own timer
        #: there and cancels it at the start of every refresh.
        self._unsub_grid_refresh: CALLBACK_TYPE | None = None
        #: Set on unload; an in-flight refresh must not re-arm the timer after
        #: it (see ``async_cancel_refresh``). Our own flag rather than the
        #: base class's private shutdown state, which is not API.
        self._refresh_stopped = False
        #: UI scrub position for the radar loop: how many 5-minute frames back
        #: from the newest one to show (0 = live). Set by the "Radar frame"
        #: number entity, read by the selectable-frame image; runtime-only,
        #: roll-stable (0 always = the latest frame as the buffer rotates).
        self.radar_frame_offset: int = 0

    def _resolve_location(
        self, hass: HomeAssistant, config_entry: ShmuConfigEntry
    ) -> tuple[float, float]:
        """Resolve the measurement point from the configured mode.

        ``hass`` uses Home Assistant's home coordinates; ``custom`` uses the
        point the user picked. Anything else — including the default, a missing
        mode, or a malformed custom point — falls back to the station's own
        coordinates, so the integration can never fail to produce a location.

        Resolved once, at construction. In ``hass`` mode this snapshots HA's
        home location: if the user later moves it, the measurement point only
        updates when the entry reloads (which the options flow forces anyway).
        This matches the deliberate "resolve once" design — the forecast/radar
        caches key on the upstream file path, so live re-resolution would be
        ignored until a reload regardless.
        """
        options = config_entry.options
        if self.location_mode == LOCATION_MODE_HASS:
            return hass.config.latitude, hass.config.longitude
        if self.location_mode == LOCATION_MODE_CUSTOM:
            location = options.get(CONF_LOCATION) or {}
            latitude = location.get(CONF_LATITUDE)
            longitude = location.get(CONF_LONGITUDE)
            if latitude is not None and longitude is not None:
                return latitude, longitude
        return self.station.latitude, self.station.longitude

    @property
    def observation(self) -> Observation | None:
        """The station's reading, carried forward across one-cycle dropouts.

        Returns the last reading we saw, or ``None`` once it is older than
        ``OBSERVATION_STALE_AFTER`` (a genuine outage, not a transient gap).
        """
        obs = self._last_observation
        if obs is None or self._last_observation_at is None:
            return None
        if dt_util.utcnow() - self._last_observation_at > OBSERVATION_STALE_AFTER:
            return None
        return obs

    def neighbour_observations(self) -> dict[int, Observation]:
        """Other stations' readings that are current enough to borrow from.

        Empty once the newest snapshot we acquired is older than
        ``OBSERVATION_STALE_AFTER`` (so a frozen feed stops lending, just as
        it stops renewing the station's own reading), and otherwise only the
        records that keep up with their own snapshot (:func:`_reading_is_current`).
        Unlike the station's own reading, nothing is carried forward: a
        neighbour missing from this snapshot simply is not offered.
        """
        if (
            self.data is None
            or self._last_observation_snapshot_at is None
            or dt_util.utcnow() - self._last_observation_snapshot_at
            > OBSERVATION_STALE_AFTER
        ):
            return {}
        snapshot = self.data.observations
        feed_now = _feed_now(snapshot)
        if feed_now is None:
            return {}
        return {
            ind_kli: obs
            for ind_kli, obs in snapshot.observations.items()
            if ind_kli != self.station.ind_kli
            and feed_now - obs.measured_at <= OBSERVATION_STALE_AFTER
        }

    @property
    def sea_level_pressure(self) -> SourcedReading | None:
        """Sea-level pressure: the station's own, else a nearby station's.

        Shared by the sea-level pressure sensor, the weather entity and
        diagnostics so they always agree on the value and its source. See
        :data:`shmu_opendata.BORROW_RULES` for which neighbours qualify.
        """
        return borrow(
            BORROW_RULES["sea_level_pressure"],
            self.station,
            self.observation,
            self.neighbour_observations(),
        )

    def _carry_forward_remaining(self) -> timedelta | None:
        """How much longer the cached reading is served, for logging.

        ``None`` when nothing is being carried forward — either no reading has
        been cached yet (the station was already missing when we started) or
        the cached one has aged out. In both cases entities are unavailable
        *now*, not in ``OBSERVATION_STALE_AFTER``. The window runs from when
        the reading was acquired, so by the time a dropout is noticed part of
        it is already spent.
        """
        if self._last_observation_at is None:
            return None
        remaining = OBSERVATION_STALE_AFTER - (
            dt_util.utcnow() - self._last_observation_at
        )
        if remaining <= timedelta():
            return None
        # Whole seconds: the microseconds are noise in a log line.
        return timedelta(seconds=round(remaining.total_seconds()))

    @property
    def gauge_observation(self) -> GaugeObservation | None:
        """The nearest rain gauge's reading, carried across brief dropouts.

        Mirrors :attr:`observation`: the last reading we actually fetched, or
        ``None`` once it is older than ``OBSERVATION_STALE_AFTER``.
        """
        obs = self._last_gauge_observation
        if obs is None or self._last_gauge_observation_at is None:
            return None
        if dt_util.utcnow() - self._last_gauge_observation_at > OBSERVATION_STALE_AFTER:
            return None
        return obs

    @property
    def last_success_at(self) -> datetime | None:
        """When the last fully-successful update completed (UTC)."""
        return self._last_success_at

    @property
    def failures_since_success(self) -> int:
        """Consecutive failed updates since the last successful one."""
        return self._failures_since_success

    @property
    def has_recent_success(self) -> bool:
        """Whether the last successful update is still within the freshness window.

        Drives entity availability so a single failed cycle does not blank the
        UI: cached supplementary data (warnings, radar) is shown for up to
        ``OBSERVATION_STALE_AFTER`` after the last good fetch. Only a genuine
        multi-cycle outage tips entities to *unavailable*.
        """
        if self._last_success_at is None:
            return False
        return dt_util.utcnow() - self._last_success_at <= OBSERVATION_STALE_AFTER

    @property
    def next_refresh_at(self) -> datetime | None:
        """When the next grid-aligned refresh is scheduled (UTC)."""
        return self._next_refresh_at

    def selected_radar_frame(self) -> RadarFrame | None:
        """The buffered radar frame the UI scrubber points at.

        Resolves :attr:`radar_frame_offset` against the current loop buffer,
        clamped so it stays valid as the buffer grows/rotates. ``None`` when
        no radar is held. Shared by the "Radar frame" number and the
        selectable-frame image so they never disagree on which frame is
        shown.
        """
        radar = self.data.radar if self.data else None
        if radar is None or not radar.frames:
            return None
        offset = max(0, min(self.radar_frame_offset, len(radar.frames) - 1))
        return radar.frames[-1 - offset]

    def _offset_seconds(self) -> int:
        """Auto-tuned delay after the grid boundary.

        Tracks the worst recent publish lag (so we don't fetch the previous
        file) plus a fixed safety pad, clamped to a sane range.
        """
        lag = max(self._recent_lags) if self._recent_lags else 0.0
        return int(
            min(
                max(lag + POLL_OFFSET_PAD_SECONDS, POLL_OFFSET_MIN_SECONDS),
                POLL_OFFSET_MAX_SECONDS,
            )
        )

    @callback
    def async_schedule_refresh(self) -> None:
        """(Re)arm the one-shot timer for the next grid boundary + offset."""
        if self._refresh_stopped or self.hass.is_stopping:
            return
        if self._unsub_grid_refresh is not None:
            self._unsub_grid_refresh()
        now = dt_util.utcnow()
        target = _next_grid_time(now, POLL_INTERVAL_MINUTES) + timedelta(
            seconds=self._offset_seconds()
        )
        self._next_refresh_at = target
        self._unsub_grid_refresh = async_track_point_in_utc_time(
            self.hass, self._handle_scheduled_refresh, target
        )

    @callback
    def async_cancel_refresh(self) -> None:
        """Stop grid polling for good (called on unload).

        Cancelling the pending timer is not enough on its own: a scheduled
        refresh already in flight has cleared its handle and re-arms when it
        finishes, so the stop is recorded for :meth:`async_schedule_refresh`
        to honour. A reload builds a new coordinator, so this is one-way.
        """
        self._refresh_stopped = True
        if self._unsub_grid_refresh is not None:
            self._unsub_grid_refresh()
            self._unsub_grid_refresh = None

    @callback
    def _handle_scheduled_refresh(self, _now: datetime) -> None:
        """Start the poll as a background task, which a shutdown cancels.

        Home Assistant leaves any other task running until the end of the
        shutdown and then logs a warning about it.
        """
        self._unsub_grid_refresh = None
        if self.hass.is_stopping:
            return
        self.config_entry.async_create_background_task(
            self.hass, self._async_scheduled_refresh(), f"{DOMAIN} scheduled refresh"
        )

    async def _async_scheduled_refresh(self) -> None:
        try:
            await self.async_request_refresh()
        finally:
            # Always keep polling, even if this cycle failed — unless the
            # entry was unloaded or Home Assistant is stopping, which the
            # scheduler checks.
            self.async_schedule_refresh()

    def _keep_previous[T](
        self, result: T | BaseException, label: str, fallback: T | None
    ) -> T | None:
        """Resolve a supplementary fetch result for the coordinator.

        Returns ``result`` on success, or ``fallback`` (the last good value) if
        it failed with an ordinary ``Exception``. A non-``Exception``
        ``BaseException`` — ``CancelledError`` from a gather() on
        shutdown/reload — is re-raised so cooperative cancellation is never
        swallowed.

        Logs per feed on transitions only (Home Assistant's
        ``log-when-unavailable`` rule): a warning when ``label`` starts failing,
        an info line when it recovers, debug in between. An outage lasting
        hours would otherwise write the same warning every five minutes.
        """
        if isinstance(result, BaseException):
            if not isinstance(result, Exception):
                raise result
            if label in self._failing_feeds:
                _LOGGER.debug(
                    "SHMÚ %s still unavailable, keeping previous: %s", label, result
                )
            else:
                self._failing_feeds.add(label)
                _LOGGER.warning(
                    "SHMÚ %s unavailable, keeping previous: %s", label, result
                )
            return fallback
        if label in self._failing_feeds:
            self._failing_feeds.discard(label)
            _LOGGER.info("SHMÚ %s available again", label)
        return result

    def _record_publish_lag(self, snapshot: ObservationSnapshot) -> None:
        """Feed the offset auto-tuner from the file's Last-Modified time."""
        published = snapshot.published_at
        if published is None:
            return
        grid = _grid_floor(published, POLL_INTERVAL_MINUTES)
        lag = (published - grid).total_seconds()
        if 0 <= lag < POLL_INTERVAL_MINUTES * 60:
            self._recent_lags.append(lag)

    def _log_station_presence(self, data: ShmuData) -> None:
        """Log (once per transition) whether the chosen station is reporting.

        A station can drop out of a 5-minute snapshot; its last
        reading is carried forward (see :attr:`observation`) and only a
        dropout outlasting the freshness window makes its entities go
        unavailable. Without this an operator has no idea why.
        """
        ind_kli = self.station.ind_kli
        present = ind_kli in data.observations.observations
        if present and not self._station_present:
            _LOGGER.info("SHMÚ station %s is reporting again", ind_kli)
        elif not present and self._station_present:
            remaining = self._carry_forward_remaining()
            if remaining is None:
                _LOGGER.info(
                    "SHMÚ station %s is not in the latest observation snapshot "
                    "(%s) and no recent reading is cached, so its entities are "
                    "unavailable until it reports again",
                    ind_kli,
                    data.observations.source,
                )
            else:
                _LOGGER.info(
                    "SHMÚ station %s is not in the latest observation snapshot "
                    "(%s); its last reading is served for another %s, after "
                    "which its entities go unavailable until it reports again",
                    ind_kli,
                    data.observations.source,
                    remaining,
                )
        self._station_present = present

    def _log_gauge_presence(self, snapshot: GaugeSnapshot) -> None:
        """Log rain-gauge presence transitions.

        The gauge network is denser but patchier than the station one, so a
        gauge dropping out is the likeliest reason for a silent precipitation
        sensor. Called only with a freshly fetched snapshot.
        """
        ind_zra = self.gauge.ind_zra
        present = ind_zra in snapshot.observations
        if present and not self._gauge_present:
            _LOGGER.info(
                "SHMÚ rain gauge %s is back in the precipitation snapshot; its "
                "sensor recovers once that reading is current with the rest of "
                "the network, which a backfill dump is not",
                ind_zra,
            )
        elif not present and self._gauge_present:
            _LOGGER.info(
                "SHMÚ rain gauge %s (%s) is not in the latest precipitation "
                "snapshot (%s); its last reading is served for up to %s more, "
                "after which the sensor goes unavailable until it reports again",
                ind_zra,
                self.gauge.name,
                snapshot.source,
                OBSERVATION_STALE_AFTER,
            )
        self._gauge_present = present

    async def _async_update_data(self) -> ShmuData:
        try:
            data = await self._fetch()
        except Exception:
            self._failures_since_success += 1
            raise

        self._last_success_at = dt_util.utcnow()
        self._failures_since_success = 0
        # Only a *new* snapshot carries a new reading. When the newest file is
        # unchanged the client hands back the previous object, and counting
        # that as an acquisition would renew the station's last reading on
        # every poll — so a feed that stopped publishing while its directory
        # listing kept answering would never go unavailable. Same rule as the
        # rain gauges (see ``_last_gauge_source``).
        if data.observations.source != self._last_observation_source:
            self._last_observation_source = data.observations.source
            self._last_observation_snapshot_at = self._last_success_at
            # A cache hit's Last-Modified is the lag already sampled when the
            # file was new; re-feeding it every poll of a stall would flush the
            # deque down to that one value and could shrink the offset below a
            # genuinely observed worse lag.
            self._record_publish_lag(data.observations)
            obs = data.observations.observations.get(self.station.ind_kli)
            if obs is not None:
                self._last_observation = obs
                self._last_observation_at = self._last_success_at
            self._log_station_presence(data)
        return data

    async def _async_refresh(self, *args: object, **kwargs: object) -> None:
        """Refresh data, then force-notify on consecutive failures.

        ``DataUpdateCoordinator._async_refresh`` early-returns without
        notifying listeners when both this and the previous cycle failed,
        because it assumes availability flips on the success boundary. Our
        entities stay available *during* the freshness window after a failure
        (see :attr:`has_recent_success` and ``observation``) and need to flip
        to *unavailable* once that window expires — so each polling cycle
        must give them a chance to re-evaluate, even when the success state
        has not toggled.
        """
        previous_success = self.last_update_success
        await super()._async_refresh(*args, **kwargs)  # type: ignore[misc]
        if not self.last_update_success and not previous_success:
            self.async_update_listeners()

    async def _fetch(self) -> ShmuData:
        previous = self.data

        observations_coro = self._client.async_get_observations(
            previous=previous.observations if previous else None
        )
        warnings_coro = self._client.async_get_warnings(
            previous=previous.warnings if previous else None
        )
        web_coro = self._client.async_get_web_conditions()
        # Forecast discovery is cheap (small directory listings); the large
        # GRIB2 set is re-downloaded only when the model run folder changes
        # (~4x/day), so running this every observation cycle does not increase
        # the heavy request rate — same identity-cache idea as observations.
        forecast_coro = self._client.async_get_forecast(
            self.location_latitude,
            self.location_longitude,
            previous=previous.forecast if previous else None,
        )
        # Radar discovery is a small listing too; the ~0.3 MB ODIM frame is
        # re-fetched only when a new composite is published (its path is the
        # cache key) — same identity-cache idea as observations.
        radar_coro = self._client.async_get_radar(
            self.location_latitude,
            self.location_longitude,
            previous=previous.radar if previous else None,
            tz=self.hass.config.time_zone,
            # The ladder pairs the echo with the station's own present
            # weather and temperature, and it was validated at station
            # pixels, so it is sampled there, not at the measurement location.
            echo_at=(self.station.latitude, self.station.longitude),
        )
        # A second, ~3x denser observation network (~70 KB vs the 392 KB
        # observation snapshot), on the same 5-minute grid and with the same
        # path-identity cache.
        gauges_coro = self._client.async_get_gauge_observations(
            previous=previous.gauge_observations if previous else None
        )

        observations, warnings, web, forecast, radar, gauges = await asyncio.gather(
            observations_coro,
            warnings_coro,
            web_coro,
            forecast_coro,
            radar_coro,
            gauges_coro,
            return_exceptions=True,
        )

        # Observations are mandatory: without them the integration has no data.
        if isinstance(observations, BaseException):
            if isinstance(observations, ShmuConnectionError | ShmuDataError):
                raise UpdateFailed(
                    f"Could not fetch SHMÚ observations: {observations}"
                ) from observations
            raise observations

        # Warnings & website conditions are supplementary — keep the last good
        # value on an ordinary failure instead of blanking every entity.
        warnings = self._keep_previous(
            warnings, "warnings", previous.warnings if previous else None
        )
        web = self._keep_previous(
            web, "website conditions", previous.web_conditions if previous else None
        )
        forecast = self._keep_previous(
            forecast, "forecast", previous.forecast if previous else None
        )
        # Fold the newest run into the running series: it keeps today covered
        # from local midnight when the run starts partway through the day, and
        # keeps the 00 UTC run's longer reach when a newer +72 h run is in use.
        # Runs unchanged, this still re-bounds the series to the current local
        # day, so a day rolling over drops yesterday without waiting for a run.
        forecast = _merge_forecast_runs(
            previous.forecast if previous else None,
            forecast,
            dt_util.start_of_local_day(),
        )
        radar = self._keep_previous(
            radar, "radar", previous.radar if previous else None
        )

        # Record the gauge reading *here*, while a genuine fetch is still
        # distinguishable from the kept-previous fallback below. Doing it
        # after `self._keep_previous` would refresh the acquisition time from a
        # stale snapshot on every cycle of a gauge-feed outage, so the sensor
        # would never go unavailable.
        #
        # Only a reading that is current *within its own snapshot* counts (see
        # `_reading_is_current`); a backfilled one leaves both fields
        # untouched, so the acquisition time keeps ageing and the sensor goes
        # unavailable on schedule rather than serving day-old rain as current.
        if not isinstance(gauges, BaseException) and (
            gauges.source != self._last_gauge_source
        ):
            # Only a *new* snapshot can carry a new reading: when the newest
            # file is unchanged the client hands back the previous object, and
            # counting that as an acquisition would keep a frozen reading
            # alive for as long as the listing kept succeeding. (SHMÚ has not
            # been seen to stall — 9190 files over the 32-day archive with no
            # gap — but a cache hit is not evidence of a reading either way.)
            self._last_gauge_source = gauges.source
            self._log_gauge_presence(gauges)
            gauge_obs = gauges.observations.get(self.gauge.ind_zra)
            if gauge_obs is not None and _reading_is_current(gauge_obs, gauges):
                self._last_gauge_observation = gauge_obs
                self._last_gauge_observation_at = dt_util.utcnow()
        gauges = self._keep_previous(
            gauges,
            "rain gauges",
            previous.gauge_observations if previous else None,
        )

        return ShmuData(
            observations=observations,
            warnings=warnings,
            web_conditions=web,
            forecast=forecast,
            radar=radar,
            gauge_observations=gauges,
        )
