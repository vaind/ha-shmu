"""Setup / entity tests with a stubbed SHMÚ client."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import cache
from unittest.mock import PropertyMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_LATITUDE, CONF_LONGITUDE, CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

from custom_components.shmu import _async_register_frontend
from custom_components.shmu.const import (
    CONF_IND_KLI,
    CONF_LOCATION,
    CONF_LOCATION_MODE,
    DOMAIN,
    FRONTEND_URL,
    LOCATION_MODE_CUSTOM,
    LOCATION_MODE_HASS,
    LOCATION_MODE_STATION,
    OBSERVATION_STALE_AFTER,
)
from custom_components.shmu.coordinator import ShmuDataUpdateCoordinator
from custom_components.shmu.shmu_opendata import (
    ForecastSnapshot,
    GaugeSnapshot,
    ObservationSnapshot,
    RadarFrame,
    RadarSnapshot,
    ShmuConnectionError,
    WarningsSnapshot,
    WebConditionsSnapshot,
    get_station,
)
from custom_components.shmu.shmu_opendata.client import (
    _frame_label,
    _radar_snapshot,
    _render_frame,
)
from custom_components.shmu.shmu_opendata.forecast import grid_index, parse_forecast
from custom_components.shmu.shmu_opendata.parsers import (
    parse_cap_alert,
    parse_gauge_observations,
    parse_observations,
)
from custom_components.shmu.shmu_opendata.pressure import sea_level_pressure
from custom_components.shmu.shmu_opendata.radar import LocalEcho
from custom_components.shmu.shmu_opendata.website import parse_current_conditions

#: Forecast hours backed by the trimmed real GRIB2 fixtures.
_FCAST_FIXTURE_HOURS = (0, 1, 2, 24)

#: The precipitation sensors' states in the fixtures. Both report the hourly
#: rate implied by SHMÚ's 1-minute sum, so each is that minute's mm times 60.
_STATION_RATE = "12.0"  # station 11858's newest minute: 0.2 mm
_KOLAROVO_RATE = "24.0"  # gauge 17720 (nearest Hurbanovo): 0.4 mm
_KOLIBA_RATE = "72.0"  # gauge 17140 (nearest Bratislava): 1.2 mm

#: Every poll of the fake client renders the same fixture frames, and the
#: render is pure with frozen results, so we render each combination once.
_render_fixture_frame = cache(_render_frame)


class _FakeClient:
    """Stand-in for ShmuClient returning canned, fixture-derived snapshots."""

    def __init__(self, load: Callable[[str], bytes]) -> None:
        self._load = load
        #: When True, the next snapshot omits the configured station.
        self.drop_station: int | None = None
        #: Same, for the (independent) rain-gauge feed.
        self.drop_gauge: int | None = None
        #: When set, every fetch raises this — simulates an upstream outage.
        self.fail_with: Exception | None = None
        #: When set, only the rain-gauge fetch raises — that feed is
        #: supplementary, so it fails independently of the observations.
        self.fail_gauges_with: Exception | None = None
        #: Minutes to advance every gauge reading's ``measured_at`` by, so a
        #: test can simulate the network progressing between polls.
        self.gauge_minutes_advanced: int = 0
        #: ``(ind_zra, minutes)`` holding one gauge that far *behind* the rest
        #: of the snapshot — what an upstream backfill dump looks like: its
        #: own timestamps still advance, but they trail the live network.
        self.gauge_lag: tuple[int, int] | None = None
        #: Pin the gauge snapshot's source path, so repeated fetches look like
        #: the newest file never changing — a stalled feed. The real client
        #: then returns the previous snapshot untouched; this mimics that.
        self.gauge_source_frozen: bool = False
        #: Same, for the observation feed: the newest ``aws1min`` file never
        #: changes, so the client keeps handing back the previous snapshot.
        self.observation_source_frozen: bool = False
        #: ``{alias: source}``: also serve station ``source``'s reading under
        #: each ``alias``, so a station absent from the fixture can be set up.
        self.station_aliases: dict[int, int] = {}
        #: ``(ind_kli, minutes)`` holding one station that far behind the rest
        #: of the snapshot, as ``gauge_lag`` does for the rain gauges.
        self.station_lag: tuple[int, int] | None = None
        #: Coordinates the forecast/radar fetchers were last called with, so
        #: tests can assert the measurement location reaches the client.
        self.forecast_coords: tuple[float, float] | None = None
        self.radar_coords: tuple[float, float] | None = None
        self.radar_echo_at: tuple[float, float] | None = None
        #: ``(valid_at, echo)`` for the newest radar frame, overriding the
        #: fixture's 2026-05-17 frame, so a test can present a current echo.
        self.radar_newest: tuple[datetime, LocalEcho | None] | None = None
        self._serial = 0

    async def async_get_observations(self, previous=None) -> ObservationSnapshot:
        if self.fail_with is not None:
            raise self.fail_with
        if self.observation_source_frozen and previous is not None:
            # The real client returns ``previous`` itself on a cache hit.
            return previous
        observations = parse_observations(self._load("observations.json"))
        if self.drop_station is not None:
            observations.pop(self.drop_station, None)
        for alias, source in self.station_aliases.items():
            observations[alias] = replace(observations[source], ind_kli=alias)
        if self.station_lag is not None:
            ind_kli, minutes = self.station_lag
            behind = observations[ind_kli]
            observations[ind_kli] = replace(
                behind, measured_at=behind.measured_at - timedelta(minutes=minutes)
            )
        self._serial += 1
        return ObservationSnapshot(
            observations=observations,
            source=f"test-{self._serial}",
            fetched_at=datetime.now(UTC),
            published_at=None,
        )

    async def async_get_gauge_observations(self, previous=None) -> GaugeSnapshot:
        if self.fail_gauges_with is not None:
            raise self.fail_gauges_with
        if self.fail_with is not None:
            raise self.fail_with
        source = (
            "test-gauges-frozen"
            if self.gauge_source_frozen
            else f"test-gauges-{self._serial}"
        )
        # The real client skips the download and returns the previous snapshot
        # when the newest file path is unchanged.
        if previous is not None and previous.source == source:
            return previous
        gauges = parse_gauge_observations(self._load("gauge_observations.json"))
        if self.drop_gauge is not None:
            gauges.pop(self.drop_gauge, None)
        if self.gauge_minutes_advanced:
            shift = timedelta(minutes=self.gauge_minutes_advanced)
            gauges = {
                k: replace(v, measured_at=v.measured_at + shift)
                for k, v in gauges.items()
            }
        if self.gauge_lag is not None:
            ind_zra, minutes = self.gauge_lag
            behind = gauges.get(ind_zra)
            if behind is not None:
                gauges[ind_zra] = replace(
                    behind, measured_at=behind.measured_at - timedelta(minutes=minutes)
                )
        return GaugeSnapshot(
            observations=gauges,
            source=source,
            fetched_at=datetime.now(UTC),
        )

    async def async_get_warnings(self, previous=None) -> WarningsSnapshot:
        return WarningsSnapshot(
            warnings=[parse_cap_alert(self._load("alert.cap.xml"))],
            source="test",
            fetched_at=datetime.now(UTC),
        )

    async def async_get_web_conditions(self) -> WebConditionsSnapshot:
        return WebConditionsSnapshot(
            conditions=parse_current_conditions(
                self._load("apocasie.html").decode("utf-8")
            ),
            fetched_at=datetime.now(UTC),
        )

    async def async_get_forecast(
        self,
        latitude: float,
        longitude: float,
        *,
        forecast_hours=None,
        previous=None,
    ) -> ForecastSnapshot:
        self.forecast_coords = (latitude, longitude)
        files = [(h, self._load(f"aladin_{h:03d}.grb")) for h in _FCAST_FIXTURE_HOURS]
        return ForecastSnapshot(
            steps=parse_forecast(files, latitude, longitude),
            run=datetime(2026, 5, 17, 12, tzinfo=UTC),
            source="test-run/20260517/1200",
            forecast_hours=tuple(_FCAST_FIXTURE_HOURS),
            grid_point=grid_index(latitude, longitude),
            fetched_at=datetime.now(UTC),
        )

    async def async_get_radar(
        self,
        latitude,
        longitude,
        *,
        product="zmax",
        previous=None,
        tz=None,
        echo_at=None,
    ) -> RadarSnapshot:
        self.radar_coords = (latitude, longitude)
        self.radar_echo_at = echo_at
        frames = []
        for m in ("10", "15", "20"):
            valid_at = datetime(2026, 5, 17, 20, int(m), tzinfo=UTC)
            # Render through the client's own helper, so the double cannot
            # drift from the picture/map pair the real client produces.
            image, map_image, echo = _render_fixture_frame(
                self._load("radar_zmax.hdf"),
                latitude,
                longitude,
                _frame_label(valid_at, tz),
                echo_at or (latitude, longitude),
            )
            frames.append(
                RadarFrame(
                    image=image,
                    map_image=map_image,
                    source=f"test-run/20260517/T_PABV22_C_LZIB_2026051720{m}00.hdf",
                    valid_at=valid_at,
                    echo=echo,
                )
            )
        if self.radar_newest is not None:
            # Stand in for a freshly published frame with a chosen echo.
            valid_at, echo = self.radar_newest
            frames[-1] = replace(frames[-1], valid_at=valid_at, echo=echo)
        return _radar_snapshot(frames, product)


@pytest.fixture
def entry(hass: HomeAssistant) -> MockConfigEntry:
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="11858",
        title="Hurbanovo",
        data={CONF_IND_KLI: 11858},
    )
    config_entry.add_to_hass(hass)
    return config_entry


async def test_setup_creates_entities(
    hass: HomeAssistant, entry: MockConfigEntry, load: Callable[[str], bytes]
) -> None:
    with patch("custom_components.shmu.ShmuClient", return_value=_FakeClient(load)):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    # Polling is driven on the upstream UTC grid, not a fixed interval.
    assert entry.runtime_data.update_interval is None

    weather = hass.states.get("weather.hurbanovo")
    assert weather is not None
    # Website says Zamračené/Dážď for Hurbanovo -> rainy.
    assert weather.state == "rainy"
    assert weather.attributes["temperature"] == 12.1

    # Values come from the latest minute (06:52) of the 3 records for 11858.
    assert hass.states.get("sensor.hurbanovo_temperature").state == "12.1"
    # Raw station pressure (QFE) as reported; the sea-level (QFF) reduction is
    # a separate entity that lifts Hurbanovo's 115 m reading to ~1015 hPa.
    assert hass.states.get("sensor.hurbanovo_pressure").state == "1001.2"
    sea_level = hass.states.get("sensor.hurbanovo_sea_level_pressure")
    assert sea_level is not None
    assert float(sea_level.state) == pytest.approx(1015.06, abs=0.2)
    # A station that can reduce its own pressure is its own source.
    assert sea_level.attributes["source_ind_kli"] == 11858
    assert sea_level.attributes["source_distance_km"] == 0.0

    # The only warning's polygon is around Bratislava; Hurbanovo is outside it.
    assert hass.states.get("binary_sensor.hurbanovo_weather_warning").state == "off"
    assert hass.states.get("sensor.hurbanovo_warning_level").state == "none"


async def test_observation_carried_forward_across_dropout(
    hass: HomeAssistant, entry: MockConfigEntry, load: Callable[[str], bytes]
) -> None:
    client = _FakeClient(load)
    with patch("custom_components.shmu.ShmuClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert hass.states.get("sensor.hurbanovo_temperature").state == "12.1"

    # The next snapshot omits the station entirely (a one-cycle dropout).
    client.drop_station = 11858
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    # Last reading is carried forward — no flicker to unknown/unavailable.
    temperature = hass.states.get("sensor.hurbanovo_temperature")
    assert temperature.state == "12.1"
    assert hass.states.get("weather.hurbanovo").state == "rainy"


async def test_entities_survive_transient_update_failure(
    hass: HomeAssistant, entry: MockConfigEntry, load: Callable[[str], bytes]
) -> None:
    """A failed poll must not blank every entity for what is usually a blip.

    Entities stay available while the last successful fetch is within the
    ``OBSERVATION_STALE_AFTER`` window — only a genuine multi-cycle outage
    tips them to unavailable. Otherwise a brief network flake (eg. transient
    DNS / TLS error) would flicker the whole device to "Unavailable".
    """
    client = _FakeClient(load)
    # ``dt_util.utcnow`` is a cached ``functools.partial`` so ``freeze_time``
    # cannot intercept it; patch the module-level reference instead.
    now = datetime(2026, 5, 17, 12, 0, tzinfo=UTC)

    def _now() -> datetime:
        return now

    with (
        patch("custom_components.shmu.coordinator.dt_util.utcnow", _now),
        patch("custom_components.shmu.ShmuClient", return_value=client),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert hass.states.get("sensor.hurbanovo_temperature").state == "12.1"
        assert hass.states.get("weather.hurbanovo").state == "rainy"
        # The radar / warning entities live on the same device and need to
        # tolerate the same blip — they read independent coordinator data.
        assert hass.states.get("binary_sensor.hurbanovo_weather_warning").state == "off"
        assert hass.states.get("sensor.hurbanovo_warning_level").state == "none"
        assert hass.states.get("calendar.hurbanovo_weather_warnings").state == "off"
        assert hass.states.get("image.hurbanovo_radar").state is not None

        # Upstream becomes unreachable. The coordinator marks the cycle failed
        # but the freshness window hasn't expired yet.
        client.fail_with = ShmuConnectionError("transient TLS error")
        now += timedelta(minutes=10)
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()

        assert entry.runtime_data.last_update_success is False
        # Entities still serve the last good values — no flicker.
        assert hass.states.get("sensor.hurbanovo_temperature").state == "12.1"
        assert hass.states.get("weather.hurbanovo").state == "rainy"
        assert hass.states.get("binary_sensor.hurbanovo_weather_warning").state == "off"
        assert hass.states.get("sensor.hurbanovo_warning_level").state == "none"

        # The outage continues past the tolerance window: now entities flip
        # to unavailable so users (and automations) see the stale state.
        now += OBSERVATION_STALE_AFTER + timedelta(minutes=1)
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()

        assert hass.states.get("sensor.hurbanovo_temperature").state == "unavailable"
        assert hass.states.get("weather.hurbanovo").state == "unavailable"
        assert (
            hass.states.get("binary_sensor.hurbanovo_weather_warning").state
            == "unavailable"
        )
        assert hass.states.get("sensor.hurbanovo_warning_level").state == "unavailable"
        assert (
            hass.states.get("calendar.hurbanovo_weather_warnings").state
            == "unavailable"
        )


async def test_unload(
    hass: HomeAssistant, entry: MockConfigEntry, load: Callable[[str], bytes]
) -> None:
    with patch("custom_components.shmu.ShmuClient", return_value=_FakeClient(load)):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    coordinator = entry.runtime_data
    assert coordinator._unsub_grid_refresh is not None

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert coordinator._unsub_grid_refresh is None


# --- Measurement location & device naming -----------------------------------

#: A point inside the Bratislava alert polygon (48.10..48.25 N, 17.00..17.25 E),
#: which the configured station (Hurbanovo, 47.87 N 18.19 E) lies outside of.
_BRATISLAVA = (48.15, 17.11)

#: A moment within the fixture alert's onset→expiry window, so it is "active".
_DURING_ALERT = datetime(2026, 5, 16, 12, tzinfo=UTC)


async def _setup_entry(
    hass: HomeAssistant,
    load: Callable[[str], bytes],
    *,
    data: dict,
    options: dict | None = None,
    station_aliases: dict[int, int] | None = None,
    station_lag: tuple[int, int] | None = None,
) -> tuple[MockConfigEntry, _FakeClient]:
    """Set up an entry with the fake client and return both."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=str(data[CONF_IND_KLI]),
        title=data.get(CONF_NAME, "SHMÚ"),
        data=data,
        options=options or {},
    )
    entry.add_to_hass(hass)
    client = _FakeClient(load)
    client.station_aliases = station_aliases or {}
    client.station_lag = station_lag
    with patch("custom_components.shmu.ShmuClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry, client


async def test_device_name_from_config(
    hass: HomeAssistant, load: Callable[[str], bytes]
) -> None:
    entry, _ = await _setup_entry(
        hass, load, data={CONF_IND_KLI: 11858, CONF_NAME: "Cottage"}
    )
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, "11858"), entry.entry_id
    )
    assert device is not None
    assert device.name == "Cottage"


async def test_device_name_falls_back_to_station(
    hass: HomeAssistant, load: Callable[[str], bytes]
) -> None:
    # A legacy entry created before the Name field existed has no CONF_NAME.
    entry, _ = await _setup_entry(hass, load, data={CONF_IND_KLI: 11858})
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, "11858"), entry.entry_id
    )
    assert device is not None
    assert device.name == "Hurbanovo"
    assert device.model == "Synoptic station"


async def test_existing_entry_on_a_station_missing_from_the_feed_still_loads(
    hass: HomeAssistant, load: Callable[[str], bytes]
) -> None:
    # Sliač is no longer offered by the config flow, but entries created
    # while it was must still set up; with no observation, its station
    # entities are unavailable rather than the entry failing.
    entry, _ = await _setup_entry(
        hass, load, data={CONF_IND_KLI: 11903, CONF_NAME: "Sliac"}
    )
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get("sensor.sliac_temperature").state == "unavailable"
    # The forecast-backed and national entities are unaffected.
    assert hass.states.get("binary_sensor.sliac_weather_warning").state == "off"


#: A non-synoptic station whose elevation no source publishes (OSCAR does not
#: register it), but which does report station pressure.
_BARDEJOV = 11962


#: Stropkov - Tisinec, a synoptic station ~28 km from Bardejov at 216 m: an
#: admissible lender under ``BORROW_RULES["sea_level_pressure"]``.
_TISINEC = 11976


async def test_automatic_station_without_elevation(
    hass: HomeAssistant, load: Callable[[str], bytes]
) -> None:
    station = get_station(_BARDEJOV)
    assert station is not None
    assert not station.synoptic
    assert station.elevation is None
    # Hurbanovo's reading (1001.2 hPa, 12.1 °C) stands in for both stations.
    entry, _ = await _setup_entry(
        hass,
        load,
        data={CONF_IND_KLI: _BARDEJOV, CONF_NAME: "Bardejov"},
        station_aliases={_BARDEJOV: 11858, _TISINEC: 11858},
    )
    assert entry.state is ConfigEntryState.LOADED

    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, str(_BARDEJOV)), entry.entry_id
    )
    assert device is not None
    assert device.model == "Automatic weather station"

    assert hass.states.get("sensor.bardejov_temperature").state == "12.1"
    # The raw reading is the station's own, on its own (unknown) datum.
    assert hass.states.get("sensor.bardejov_pressure").state == "1001.2"

    # Bardejov cannot reduce it without an elevation, so Tisinec's reduced
    # value is shown instead, and says so.
    tisinec = get_station(_TISINEC)
    expected = sea_level_pressure(1001.2, tisinec.elevation, 12.1)
    sea_level = hass.states.get("sensor.bardejov_sea_level_pressure")
    assert float(sea_level.state) == pytest.approx(expected, abs=0.01)
    assert sea_level.attributes["source_ind_kli"] == _TISINEC
    assert sea_level.attributes["source_name"] == tisinec.name
    distance = tisinec.distance_km(station.latitude, station.longitude)
    assert 20.0 < distance < 40.0
    assert sea_level.attributes["source_distance_km"] == round(distance, 1)
    # The weather card shows the same borrowed value.
    weather = hass.states.get("weather.bardejov")
    assert weather.attributes["temperature"] == 12.1
    assert weather.attributes["pressure"] == pytest.approx(expected, abs=0.1)


async def test_no_lender_in_range_leaves_sea_level_pressure_unavailable(
    hass: HomeAssistant, load: Callable[[str], bytes]
) -> None:
    # The fixture's own stations are all over 40 km from Bardejov, or above
    # 1000 m (Lomnický Štít), so nothing may stand in.
    await _setup_entry(
        hass,
        load,
        data={CONF_IND_KLI: _BARDEJOV, CONF_NAME: "Bardejov"},
        station_aliases={_BARDEJOV: 11858},
    )
    sea_level = hass.states.get("sensor.bardejov_sea_level_pressure")
    # The station itself reports, but no value exists: unavailable, not
    # unknown, by the same per-reading rule as every other station sensor.
    assert sea_level.state == "unavailable"
    assert "source_ind_kli" not in sea_level.attributes
    assert hass.states.get("weather.bardejov").attributes.get("pressure") is None


async def test_a_lagging_neighbour_is_not_borrowed_from(
    hass: HomeAssistant, load: Callable[[str], bytes]
) -> None:
    # Tisinec is in range but its newest record trails the snapshot by more
    # than OBSERVATION_STALE_AFTER — a backfill, not a current reading.
    await _setup_entry(
        hass,
        load,
        data={CONF_IND_KLI: _BARDEJOV, CONF_NAME: "Bardejov"},
        station_aliases={_BARDEJOV: 11858, _TISINEC: 11858},
        station_lag=(_TISINEC, 45),
    )
    state = hass.states.get("sensor.bardejov_sea_level_pressure")
    assert state.state == "unavailable"


async def test_sea_level_sensor_resolves_its_source_once_per_write(
    hass: HomeAssistant, load: Callable[[str], bytes]
) -> None:
    """Availability, value and attributes come from one resolution.

    The coordinator property is time-dependent; read separately, the three
    could straddle a freshness window's edge and write an available sensor
    with no value. Once written, the entity must not consult it again.
    """
    await _setup_entry(
        hass,
        load,
        data={CONF_IND_KLI: _BARDEJOV, CONF_NAME: "Bardejov"},
        station_aliases={_BARDEJOV: 11858, _TISINEC: 11858},
    )
    entity = hass.data["entity_components"]["sensor"].get_entity(
        "sensor.bardejov_sea_level_pressure"
    )
    with patch.object(
        ShmuDataUpdateCoordinator,
        "sea_level_pressure",
        new_callable=PropertyMock,
        side_effect=AssertionError("read outside a coordinator update"),
    ):
        assert entity.available
        assert entity.native_value is not None
        assert entity.extra_state_attributes["source_ind_kli"] == _TISINEC


async def test_a_borrowed_value_outlives_the_station_dropping_out(
    hass: HomeAssistant, load: Callable[[str], bytes]
) -> None:
    """The lender's reading does not depend on the station's own.

    Bardejov leaves the feed for longer than the freshness window while
    snapshots keep coming: its own sensors go unavailable, but the value
    borrowed from Tisinec stays, because each sensor follows its own reading.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=str(_BARDEJOV),
        title="Bardejov",
        data={CONF_IND_KLI: _BARDEJOV, CONF_NAME: "Bardejov"},
    )
    entry.add_to_hass(hass)
    client = _FakeClient(load)
    client.station_aliases = {_BARDEJOV: 11858, _TISINEC: 11858}
    now = datetime(2026, 5, 17, 12, 0, tzinfo=UTC)

    def _now() -> datetime:
        return now

    with (
        patch("custom_components.shmu.coordinator.dt_util.utcnow", _now),
        patch("custom_components.shmu.ShmuClient", return_value=client),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        del client.station_aliases[_BARDEJOV]
        for _ in range(4):
            now += timedelta(minutes=12)
            await entry.runtime_data.async_refresh()
            await hass.async_block_till_done()

        assert hass.states.get("sensor.bardejov_temperature").state == "unavailable"
        sea_level = hass.states.get("sensor.bardejov_sea_level_pressure")
        assert sea_level.state != "unavailable"
        assert sea_level.attributes["source_ind_kli"] == _TISINEC


async def test_a_frozen_feed_stops_lending(
    hass: HomeAssistant, load: Callable[[str], bytes]
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=str(_BARDEJOV),
        title="Bardejov",
        data={CONF_IND_KLI: _BARDEJOV, CONF_NAME: "Bardejov"},
    )
    entry.add_to_hass(hass)
    client = _FakeClient(load)
    client.station_aliases = {_BARDEJOV: 11858, _TISINEC: 11858}
    now = datetime(2026, 5, 17, 12, 0, tzinfo=UTC)

    def _now() -> datetime:
        return now

    with (
        patch("custom_components.shmu.coordinator.dt_util.utcnow", _now),
        patch("custom_components.shmu.ShmuClient", return_value=client),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        sea_level = hass.states.get("sensor.bardejov_sea_level_pressure")
        assert sea_level.attributes["source_ind_kli"] == _TISINEC

        # The newest file stops changing: every poll is a cache hit, so the
        # lender's reading is never renewed and ages out with the station's.
        client.observation_source_frozen = True
        for _ in range(4):
            now += timedelta(minutes=12)
            await entry.runtime_data.async_refresh()
            await hass.async_block_till_done()

        assert entry.runtime_data.neighbour_observations() == {}
        assert entry.runtime_data.sea_level_pressure is None
        state = hass.states.get("sensor.bardejov_sea_level_pressure")
        assert state.state == "unavailable"


async def test_location_defaults_to_station(
    hass: HomeAssistant, load: Callable[[str], bytes]
) -> None:
    entry, client = await _setup_entry(hass, load, data={CONF_IND_KLI: 11858})
    station = get_station(11858)
    coordinator = entry.runtime_data
    assert (coordinator.location_latitude, coordinator.location_longitude) == (
        station.latitude,
        station.longitude,
    )
    # Forecast & radar are fetched at the station point.
    assert client.forecast_coords == (station.latitude, station.longitude)
    assert client.radar_coords == (station.latitude, station.longitude)


async def test_location_mode_home(
    hass: HomeAssistant, load: Callable[[str], bytes]
) -> None:
    hass.config.latitude = 49.05
    hass.config.longitude = 18.92
    entry, client = await _setup_entry(
        hass,
        load,
        data={CONF_IND_KLI: 11858},
        options={CONF_LOCATION_MODE: LOCATION_MODE_HASS},
    )
    coordinator = entry.runtime_data
    assert (coordinator.location_latitude, coordinator.location_longitude) == (
        49.05,
        18.92,
    )
    assert client.forecast_coords == (49.05, 18.92)
    # The radar crop follows the location, but the condition's echo is taken
    # at the station, where its present weather and temperature are measured.
    assert client.radar_coords == (49.05, 18.92)
    station = get_station(11858)
    assert client.radar_echo_at == (station.latitude, station.longitude)


async def test_location_mode_custom(
    hass: HomeAssistant, load: Callable[[str], bytes]
) -> None:
    entry, client = await _setup_entry(
        hass,
        load,
        data={CONF_IND_KLI: 11858},
        options={
            CONF_LOCATION_MODE: LOCATION_MODE_CUSTOM,
            CONF_LOCATION: {
                CONF_LATITUDE: _BRATISLAVA[0],
                CONF_LONGITUDE: _BRATISLAVA[1],
            },
        },
    )
    coordinator = entry.runtime_data
    assert (
        coordinator.location_latitude,
        coordinator.location_longitude,
    ) == _BRATISLAVA
    assert client.forecast_coords == _BRATISLAVA


async def test_custom_location_malformed_falls_back_to_station(
    hass: HomeAssistant, load: Callable[[str], bytes]
) -> None:
    # Custom mode but no coordinates stored — must not crash; use the station.
    entry, _ = await _setup_entry(
        hass,
        load,
        data={CONF_IND_KLI: 11858},
        options={CONF_LOCATION_MODE: LOCATION_MODE_CUSTOM},
    )
    station = get_station(11858)
    coordinator = entry.runtime_data
    assert (coordinator.location_latitude, coordinator.location_longitude) == (
        station.latitude,
        station.longitude,
    )


async def test_warnings_follow_measurement_location(
    hass: HomeAssistant, load: Callable[[str], bytes]
) -> None:
    # Station (Hurbanovo) is outside the Bratislava warning polygon, but the
    # custom measurement location is inside it — so the warning is relevant.
    with patch(
        "custom_components.shmu.coordinator.dt_util.utcnow", lambda: _DURING_ALERT
    ):
        await _setup_entry(
            hass,
            load,
            data={CONF_IND_KLI: 11858, CONF_NAME: "Bratislava"},
            options={
                CONF_LOCATION_MODE: LOCATION_MODE_CUSTOM,
                CONF_LOCATION: {
                    CONF_LATITUDE: _BRATISLAVA[0],
                    CONF_LONGITUDE: _BRATISLAVA[1],
                },
            },
        )
        state = hass.states.get("binary_sensor.bratislava_weather_warning")
        assert state.state == "on"
        assert hass.states.get("sensor.bratislava_warning_level").state != "none"
        # The headline alone is often generic, so the full text is published too.
        [warning] = state.attributes["warnings"]
        assert warning["description"] == "V okrese sa očakáva dážď."
        assert warning["instruction"] == "ZVÝŠTE POZORNOSŤ."


async def test_options_update_reloads_and_reapplies_location(
    hass: HomeAssistant, load: Callable[[str], bytes]
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="11858",
        title="Home",
        data={CONF_IND_KLI: 11858, CONF_NAME: "Home"},
        options={CONF_LOCATION_MODE: LOCATION_MODE_STATION},
    )
    entry.add_to_hass(hass)
    client = _FakeClient(load)
    with (
        patch("custom_components.shmu.ShmuClient", return_value=client),
        patch(
            "custom_components.shmu.coordinator.dt_util.utcnow",
            lambda: _DURING_ALERT,
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        station = get_station(11858)
        assert client.forecast_coords == (station.latitude, station.longitude)
        # Station is outside the alert polygon, so no warning yet.
        assert hass.states.get("binary_sensor.home_weather_warning").state == "off"

        # Move the measurement location into the Bratislava polygon. The update
        # listener reloads the entry, rebuilding the coordinator with a fresh
        # (empty) cache so the new location actually takes effect.
        hass.config_entries.async_update_entry(
            entry,
            options={
                CONF_LOCATION_MODE: LOCATION_MODE_CUSTOM,
                CONF_LOCATION: {
                    CONF_LATITUDE: _BRATISLAVA[0],
                    CONF_LONGITUDE: _BRATISLAVA[1],
                },
            },
        )
        await hass.async_block_till_done()

        assert client.forecast_coords == _BRATISLAVA
        assert hass.states.get("binary_sensor.home_weather_warning").state == "on"


async def test_rain_gauge_sensor_reads_the_nearest_gauge(
    hass: HomeAssistant, entry: MockConfigEntry, load: Callable[[str], bytes]
) -> None:
    """The gauge is chosen from the measurement location, not the station.

    Station 11858 (Hurbanovo) has no gauge of its own — the nearest is
    Kolárovo, ~19 km away — so the sensor must resolve and report it, and say
    which gauge it came from.
    """
    client = _FakeClient(load)
    with patch("custom_components.shmu.ShmuClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    state = hass.states.get("sensor.hurbanovo_rain_gauge_precipitation")
    assert state.state == _KOLAROVO_RATE
    assert state.attributes["gauge_ind_zra"] == 17720
    assert state.attributes["gauge_name"] == "Kolárovo"
    assert state.attributes["gauge_distance_km"] == pytest.approx(19.4, abs=0.5)

    # The station's own precipitation sensor is a different network and is
    # deliberately left reading the station.
    assert hass.states.get("sensor.hurbanovo_precipitation").state == _STATION_RATE


async def test_rain_gauge_follows_the_measurement_location(
    hass: HomeAssistant, load: Callable[[str], bytes]
) -> None:
    """A custom measurement point picks that point's gauge, not the station's."""
    entry, _ = await _setup_entry(
        hass,
        load,
        data={CONF_IND_KLI: 11858},
        options={
            CONF_LOCATION_MODE: LOCATION_MODE_CUSTOM,
            CONF_LOCATION: {
                CONF_LATITUDE: _BRATISLAVA[0],
                CONF_LONGITUDE: _BRATISLAVA[1],
            },
        },
    )

    assert entry.runtime_data.gauge.ind_zra == 17140
    state = hass.states.get("sensor.hurbanovo_rain_gauge_precipitation")
    assert state.state == _KOLIBA_RATE
    assert state.attributes["gauge_name"] == "Bratislava - Koliba"


async def test_rain_gauge_is_independent_of_the_station(
    hass: HomeAssistant, entry: MockConfigEntry, load: Callable[[str], bytes]
) -> None:
    """The two networks are disjoint; one dropping out must not blank the other."""
    client = _FakeClient(load)
    with patch("custom_components.shmu.ShmuClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        # The station drops out; the gauge keeps reporting.
        client.drop_station = 11858
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()

        assert (
            hass.states.get("sensor.hurbanovo_rain_gauge_precipitation").state
            == _KOLAROVO_RATE
        )


async def test_rain_gauge_survives_a_one_cycle_dropout(
    hass: HomeAssistant, entry: MockConfigEntry, load: Callable[[str], bytes]
) -> None:
    """A gauge absent from one snapshot keeps serving its last reading."""
    client = _FakeClient(load)
    with patch("custom_components.shmu.ShmuClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        client.drop_gauge = 17720
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()

        assert (
            hass.states.get("sensor.hurbanovo_rain_gauge_precipitation").state
            == _KOLAROVO_RATE
        )


async def test_rain_gauge_goes_unavailable_during_a_feed_outage(
    hass: HomeAssistant, entry: MockConfigEntry, load: Callable[[str], bytes]
) -> None:
    """A failing gauge feed must eventually surface, not freeze a reading.

    The gauge feed is *supplementary*: a failed fetch keeps the previous
    snapshot and the coordinator cycle still succeeds. So the reading's
    acquisition time may only be refreshed by a genuine fetch — refreshing it
    from the kept-previous snapshot would hold the sensor at its last value
    for ever, and it would never go unavailable.
    """
    client = _FakeClient(load)
    now = datetime(2026, 5, 17, 12, 0, tzinfo=UTC)

    def _now() -> datetime:
        return now

    with (
        patch("custom_components.shmu.coordinator.dt_util.utcnow", _now),
        patch("custom_components.shmu.ShmuClient", return_value=client),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert (
            hass.states.get("sensor.hurbanovo_rain_gauge_precipitation").state
            == _KOLAROVO_RATE
        )

        # Only the gauge feed fails; observations keep succeeding, so the
        # coordinator cycle stays successful throughout.
        client.fail_gauges_with = ShmuConnectionError("gauge feed down")
        now += timedelta(minutes=10)
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()

        assert entry.runtime_data.last_update_success is True
        # Within the window the last reading is still served.
        assert (
            hass.states.get("sensor.hurbanovo_rain_gauge_precipitation").state
            == _KOLAROVO_RATE
        )
        # ...while the station is unaffected.
        assert hass.states.get("sensor.hurbanovo_temperature").state == "12.1"

        now += OBSERVATION_STALE_AFTER + timedelta(minutes=1)
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()

        assert (
            hass.states.get("sensor.hurbanovo_rain_gauge_precipitation").state
            == "unavailable"
        )
        # The station's own entities are untouched by the gauge outage.
        assert hass.states.get("sensor.hurbanovo_temperature").state == "12.1"


async def test_rain_gauge_backfill_does_not_keep_a_stale_reading_alive(
    hass: HomeAssistant, entry: MockConfigEntry, load: Callable[[str], bytes]
) -> None:
    """A gauge whose readings advance can still be a day behind the network.

    Verified upstream on 2026-08-11: gauge 32100 was absent from every
    snapshot of the day, then published 73 rows at once whose newest was 29
    hours old. Those rows advance minute by minute, so "did the timestamp move
    forward?" accepts them — and the sensor would serve day-old rain as the
    current value, renewing it on every poll. Freshness has to be judged
    against the rest of the same snapshot.
    """
    client = _FakeClient(load)
    now = datetime(2026, 5, 17, 12, 0, tzinfo=UTC)

    def _now() -> datetime:
        return now

    with (
        patch("custom_components.shmu.coordinator.dt_util.utcnow", _now),
        patch("custom_components.shmu.ShmuClient", return_value=client),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert (
            hass.states.get("sensor.hurbanovo_rain_gauge_precipitation").state
            == _KOLAROVO_RATE
        )

        # The gauge goes offline and the network runs on ~29 h ahead of it.
        # Then the backfill dump arrives: our gauge's own newest record creeps
        # forward one minute per poll (06:53, 06:54, 06:55 …) — genuinely
        # advancing — while staying a day behind the live network. This is the
        # case a "did the timestamp advance?" test accepts and must not.
        day_behind = 29 * 60
        for step in range(1, 4):
            now += timedelta(minutes=12)
            client.gauge_minutes_advanced = day_behind + 12 * step
            # Hold our gauge back to exactly `step` minutes past its original
            # reading, so it advances while lagging the rest of the snapshot.
            client.gauge_lag = (17720, client.gauge_minutes_advanced - step)
            await entry.runtime_data.async_refresh()
            await hass.async_block_till_done()

        assert entry.runtime_data.last_update_success is True
        assert (
            hass.states.get("sensor.hurbanovo_rain_gauge_precipitation").state
            == "unavailable"
        )


async def test_rain_gauge_stays_available_while_its_readings_advance(
    hass: HomeAssistant, entry: MockConfigEntry, load: Callable[[str], bytes]
) -> None:
    """The converse: a genuinely reporting gauge never goes unavailable."""
    client = _FakeClient(load)
    now = datetime(2026, 5, 17, 12, 0, tzinfo=UTC)

    def _now() -> datetime:
        return now

    with (
        patch("custom_components.shmu.coordinator.dt_util.utcnow", _now),
        patch("custom_components.shmu.ShmuClient", return_value=client),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        # Well past the staleness window, but each poll brings a newer minute.
        for step in range(1, 4):
            now += timedelta(minutes=12)
            client.gauge_minutes_advanced = 12 * step
            await entry.runtime_data.async_refresh()
            await hass.async_block_till_done()

        assert (
            hass.states.get("sensor.hurbanovo_rain_gauge_precipitation").state
            == _KOLAROVO_RATE
        )


async def test_rain_gauge_cache_hits_do_not_keep_a_frozen_reading_alive(
    hass: HomeAssistant, entry: MockConfigEntry, load: Callable[[str], bytes]
) -> None:
    """An unchanged upstream file carries no new reading.

    The client returns the previous snapshot when the newest file path has not
    changed. Counting that as an acquisition would keep the held reading alive
    for as long as the directory listing kept succeeding, so a feed that
    stopped publishing would never surface.
    """
    client = _FakeClient(load)
    now = datetime(2026, 5, 17, 12, 0, tzinfo=UTC)

    def _now() -> datetime:
        return now

    with (
        patch("custom_components.shmu.coordinator.dt_util.utcnow", _now),
        patch("custom_components.shmu.ShmuClient", return_value=client),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert (
            hass.states.get("sensor.hurbanovo_rain_gauge_precipitation").state
            == _KOLAROVO_RATE
        )

        # Upstream stops publishing: the newest file never changes, so every
        # poll is a cache hit returning the very same snapshot object.
        client.gauge_source_frozen = True
        for _ in range(4):
            now += timedelta(minutes=12)
            await entry.runtime_data.async_refresh()
            await hass.async_block_till_done()

        assert entry.runtime_data.last_update_success is True
        assert (
            hass.states.get("sensor.hurbanovo_rain_gauge_precipitation").state
            == "unavailable"
        )


async def test_observation_cache_hits_do_not_keep_a_frozen_reading_alive(
    hass: HomeAssistant, entry: MockConfigEntry, load: Callable[[str], bytes]
) -> None:
    """The station counterpart of the rain-gauge test above.

    If SHMÚ stops publishing ``aws1min`` files while the directory listing
    keeps answering, every poll is a cache hit that returns the previous
    snapshot. The cycle succeeds, but no new reading arrived — counting it as
    one would serve the last reading as current for as long as the outage
    lasted.
    """
    client = _FakeClient(load)
    now = datetime(2026, 5, 17, 12, 0, tzinfo=UTC)

    def _now() -> datetime:
        return now

    with (
        patch("custom_components.shmu.coordinator.dt_util.utcnow", _now),
        patch("custom_components.shmu.ShmuClient", return_value=client),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert hass.states.get("sensor.hurbanovo_temperature").state == "12.1"

        client.observation_source_frozen = True
        for _ in range(4):
            now += timedelta(minutes=12)
            await entry.runtime_data.async_refresh()
            await hass.async_block_till_done()

        assert entry.runtime_data.last_update_success is True
        assert entry.runtime_data.observation is None
        assert hass.states.get("sensor.hurbanovo_temperature").state == "unavailable"


async def test_setup_succeeds_when_the_gauge_feed_fails_from_the_start(
    hass: HomeAssistant, entry: MockConfigEntry, load: Callable[[str], bytes]
) -> None:
    """The rain-gauge feed is supplementary: losing it must not cost the entry.

    This is the branch where there is no previous snapshot to fall back on, so
    ``ShmuData.gauge_observations`` is ``None`` for the whole life of the
    entry. Everything driven by the observation feed has to carry on, and only
    the gauge sensor goes unavailable.
    """
    client = _FakeClient(load)
    client.fail_gauges_with = ShmuConnectionError("gauge feed down at startup")

    with patch("custom_components.shmu.ShmuClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.last_update_success is True
    assert entry.runtime_data.data.gauge_observations is None

    # The station's own entities are untouched by the gauge feed being down.
    assert hass.states.get("sensor.hurbanovo_temperature").state == "12.1"
    assert hass.states.get("sensor.hurbanovo_precipitation").state == _STATION_RATE
    assert hass.states.get("weather.hurbanovo").state == "rainy"

    # The gauge sensor exists but has never had a reading.
    gauge_sensor = hass.states.get("sensor.hurbanovo_rain_gauge_precipitation")
    assert gauge_sensor.state == "unavailable"
    # Its gauge is still resolved, so the attributes still say which one it is
    # once the feed recovers.
    assert entry.runtime_data.gauge.ind_zra == 17720


async def test_supplementary_outage_logs_once_and_recovery_once(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    load: Callable[[str], bytes],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An hours-long feed outage warns on the way down, not on every poll.

    Home Assistant's ``log-when-unavailable`` convention: one warning when a
    source becomes unavailable, one info line when it comes back, and only
    debug output for the polls in between.
    """
    client = _FakeClient(load)
    with patch("custom_components.shmu.ShmuClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        caplog.clear()

        client.fail_gauges_with = ShmuConnectionError("gauge feed down")
        for _ in range(3):
            await entry.runtime_data.async_refresh()
            await hass.async_block_till_done()

        outage = [
            r
            for r in caplog.records
            if "rain gauges unavailable" in r.getMessage() and r.levelname == "WARNING"
        ]
        assert len(outage) == 1
        assert "keeping previous: gauge feed down" in outage[0].getMessage()

        caplog.clear()
        client.fail_gauges_with = None
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()

    recovered = [
        r
        for r in caplog.records
        if "rain gauges" in r.getMessage() and "available again" in r.getMessage()
    ]
    assert [r.levelname for r in recovered] == ["INFO"]
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


async def test_gauge_feed_recovers_without_a_reload(
    hass: HomeAssistant, entry: MockConfigEntry, load: Callable[[str], bytes]
) -> None:
    """Having started with no gauge data, the sensor picks up when it returns."""
    client = _FakeClient(load)
    client.fail_gauges_with = ShmuConnectionError("gauge feed down at startup")

    with patch("custom_components.shmu.ShmuClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert (
            hass.states.get("sensor.hurbanovo_rain_gauge_precipitation").state
            == "unavailable"
        )

        client.fail_gauges_with = None
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()

    assert (
        hass.states.get("sensor.hurbanovo_rain_gauge_precipitation").state
        == _KOLAROVO_RATE
    )


async def test_map_overlay_plugin_is_served(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    load: Callable[[str], bytes],
    hass_client: ClientSessionGenerator,
) -> None:
    """The ha-map-card plugin ships with the integration and is served by it.

    A dashboard imports it straight from this URL, so it needs no HACS
    download and no Lovelace resource — but the response must be JavaScript,
    or the card's dynamic import is rejected by the browser.
    """
    with patch("custom_components.shmu.ShmuClient", return_value=_FakeClient(load)):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    response = await (await hass_client()).get(FRONTEND_URL)
    assert response.status == 200
    assert "javascript" in response.headers["Content-Type"]
    assert "imageOverlay" in await response.text()


async def test_second_station_does_not_re_register_the_plugin(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    load: Callable[[str], bytes],
    hass_client: ClientSessionGenerator,
) -> None:
    """Tracking two stations must still set up: the route is per instance, and
    registering the same path twice raises."""
    second = MockConfigEntry(
        domain=DOMAIN,
        unique_id="11813",
        title="Bratislava - Koliba",
        data={CONF_IND_KLI: 11813},
    )
    second.add_to_hass(hass)

    # Setting up the component brings up every entry of the domain, so this
    # one call exercises both stations.
    with patch("custom_components.shmu.ShmuClient", return_value=_FakeClient(load)):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert second.state is ConfigEntryState.LOADED
    assert (await (await hass_client()).get(FRONTEND_URL)).status == 200


async def test_failed_plugin_registration_is_not_remembered(
    hass: HomeAssistant, hass_client: ClientSessionGenerator
) -> None:
    """A registration that raised must not count as done.

    The route is claimed before the await so two entries cannot register it at
    once, but keeping that claim after a failure would let the next attempt
    skip registration and bring the entry up with a plugin URL that 404s.
    """
    await async_setup_component(hass, "http", {})

    with (
        patch.object(
            hass.http, "async_register_static_paths", side_effect=OSError("nope")
        ),
        pytest.raises(OSError, match="nope"),
    ):
        await _async_register_frontend(hass)

    await _async_register_frontend(hass)
    assert (await (await hass_client()).get(FRONTEND_URL)).status == 200
