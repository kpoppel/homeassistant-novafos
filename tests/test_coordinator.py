"""Statistics import tests for the Novafos coordinator."""

import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest
from homeassistant.components.recorder import statistics as recorder_statistics
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import valid_statistic_id
from homeassistant.components.sensor import SensorStateClass
from homeassistant.core import State
from pytest_homeassistant_custom_component.common import mock_restore_cache_with_extra_data

from custom_components import novafos as integration
from custom_components.novafos import coordinator as coordinator_module
from custom_components.novafos import estimated_water
from custom_components.novafos.config_flow import OptionsFlowHandler
from custom_components.novafos.const import (
    DOMAIN,
    HEATING_SENSOR_TYPES,
    METHOD,
    MITID,
)
from custom_components.novafos.coordinator import (
    NovafosUpdateCoordinator,
)
from custom_components.novafos.mitid_login import MITID_LOGIN
from custom_components.novafos.services import async_setup_services
from custom_components.novafos.sensor import async_setup_entry as async_setup_sensors


@pytest.mark.asyncio
async def test_entry_setup_finishes_before_initial_mitid_import(monkeypatch):
    import_started = asyncio.Event()
    allow_import_to_finish = asyncio.Event()
    forward_platforms = AsyncMock()

    async def sync(token):
        forward_platforms.assert_awaited_once()
        import_started.set()
        await allow_import_to_finish.wait()

    coordinator = Mock(
        async_refresh=AsyncMock(), async_sync_with_token=AsyncMock(side_effect=sync)
    )
    monkeypatch.setattr(
        integration, "NovafosUpdateCoordinator", Mock(return_value=coordinator)
    )
    monkeypatch.setattr(integration, "async_setup_services", AsyncMock())
    login = Mock()
    login.take_initial_token.return_value = "one-shot-token"
    hass = SimpleNamespace(
        config=SimpleNamespace(time_zone="Europe/Copenhagen"),
        config_entries=SimpleNamespace(async_forward_entry_setups=forward_platforms),
        data={MITID_LOGIN: login},
    )
    tasks = []

    def schedule(_hass, target, name):
        task = asyncio.create_task(target, name=name)
        tasks.append(task)
        return task

    entry = Mock(
        entry_id="entry-id",
        unique_id="meter-id",
        data={},
        options={METHOD: MITID},
        async_create_background_task=schedule,
    )

    try:
        assert await asyncio.wait_for(integration.async_setup_entry(hass, entry), 1)
        await asyncio.wait_for(import_started.wait(), 1)
        assert len(tasks) == 1 and not tasks[0].done()
        coordinator.async_refresh.assert_awaited_once()
        coordinator.async_sync_with_token.assert_awaited_once_with("one-shot-token")
        login.take_initial_token.assert_called_once_with("meter-id")
    finally:
        allow_import_to_finish.set()
        for task in tasks:
            await task


@pytest.mark.asyncio
async def test_saved_grouped_setting_creates_hourly_sensors_and_opt_in_estimate():
    coordinator = Mock()
    coordinator.data = ({"water": [], "heating": []}, None)
    entry = SimpleNamespace(
        entry_id="entry-id",
        data={"name": "Novafos", "use_grouped_sensors": True},
        options={"use_grouped_sensors": True},
    )
    hass = SimpleNamespace(
        data={DOMAIN: {entry.entry_id: {"coordinator": coordinator}}}
    )
    add_entities = Mock()
    await async_setup_sensors(hass, entry, add_entities)
    entities = add_entities.call_args.args[0]
    estimate = next(
        entity
        for entity in entities
        if isinstance(entity, estimated_water.EstimatedWaterSensor)
    )
    assert not estimate.entity_registry_enabled_default
    assert {entity.unique_id for entity in entities if entity is not estimate} == {
        "novafos-water-statistics",
        "novafos-heating-statistics",
    }
    assert all(
        entity.entity_description.key == "statistics"
        for entity in entities
        if entity is not estimate
    )


@pytest.mark.asyncio
async def test_four_instances_have_independent_statistics_and_sensors(monkeypatch):
    async def execute(function, *args):
        return function(*args)

    monkeypatch.setattr(
        coordinator_module,
        "get_instance",
        Mock(return_value=SimpleNamespace(async_add_executor_job=execute)),
    )
    monkeypatch.setattr(
        coordinator_module, "get_last_statistics", Mock(return_value={})
    )
    history = Mock(return_value={})
    monkeypatch.setattr(coordinator_module, "statistics_during_period", history)
    internal = Mock()
    external = Mock()
    monkeypatch.setattr(coordinator_module, "async_import_statistics", internal)
    monkeypatch.setattr(coordinator_module, "async_add_external_statistics", external)
    entity_ids = set()
    unique_ids = set()
    for customer_id in ("11", "22"):
        for meter_type, point_id in (("water", "101"), ("heating", "102")):
            entry = SimpleNamespace(
                entry_id=f"{customer_id}_{point_id}",
                options={},
                data={
                    "name": "Novafos",
                    "customer_id": customer_id,
                    "measurement_point_id": point_id,
                    "meter_type": meter_type,
                },
            )
            api = Mock()
            api.get_meter_types.return_value = [{"type": meter_type}]
            api.get_available_time_series_periods.return_value = datetime(2026, 1, 1)
            api.get_statistics.return_value = {
                meter_type: [{"DateFrom": "2026-10-01T00:00:00", "Value": 1.0}]
            }
            hass = SimpleNamespace(
                config=SimpleNamespace(time_zone="Europe/Copenhagen"),
                async_add_executor_job=execute,
            )
            coordinator = SimpleNamespace(hass=hass, api=api, entry=entry)
            fetched = await NovafosUpdateCoordinator._insert_statistics(
                coordinator, False
            )
            await NovafosUpdateCoordinator._insert_external_hourly_statistics(
                coordinator, fetched
            )
            entity_coordinator = Mock()
            entity_coordinator.data = ({meter_type: []}, None)
            hass.data = {DOMAIN: {entry.entry_id: {"coordinator": entity_coordinator}}}
            add_entities = Mock()
            await async_setup_sensors(hass, entry, add_entities)
            entity = add_entities.call_args.args[0][0]
            expected = (
                f"sensor.novafos_{customer_id}_{point_id}_{meter_type}_statistics"
            )
            assert entity.entity_id == expected
            entity_ids.add(entity.entity_id)
            unique_ids.add(entity.unique_id)
            assert internal.call_args.args[1]["statistic_id"] == expected
            assert external.call_args.args[1]["statistic_id"] == (
                f"novafos:{customer_id}_{point_id}_{meter_type}_hourly_consumption"
            )
            assert history.call_args.args[3] == {expected}
    assert len(entity_ids) == len(unique_ids) == external.call_count == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [None, "entry-1"])
async def test_token_service_refreshes_all_or_selected_entry(target):
    coordinators = {
        f"entry-{index}": SimpleNamespace(
            async_refresh=AsyncMock(),
            entry=SimpleNamespace(options={METHOD: MITID} if index == 3 else {}),
        )
        for index in range(4)
    }
    services = Mock()
    services.has_service.return_value = False
    hass = SimpleNamespace(
        services=services,
        data={
            DOMAIN: {key: {"coordinator": value} for key, value in coordinators.items()}
        },
    )
    await async_setup_services(hass, coordinators["entry-0"])
    handler = services.async_register.call_args.args[2]
    data = {"access_token": "new-token", "access_token_date_updated": ""}
    if target is not None:
        data["config_entry_id"] = target
    await handler(SimpleNamespace(data=data))
    for entry_id, coordinator in coordinators.items():
        if (target is None and entry_id != "entry-3") or entry_id == target:
            assert coordinator.access_token == "new-token"
            assert coordinator.access_token_date_updated
            coordinator.async_refresh.assert_awaited_once()
        else:
            coordinator.async_refresh.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("data", "options", "external"),
    [
        ({"use_grouped_sensors": True}, {}, True),
        (
            {"use_grouped_sensors": True},
            {"use_external_statistics": False},
            False,
        ),
        (
            {"use_external_statistics": False},
            {"use_external_statistics": True},
            True,
        ),
        (
            {"use_grouped_sensors": False, "use_external_statistics": False},
            {},
            False,
        ),
    ],
)
async def test_external_statistics_respects_entry_options(data, options, external):
    async def run_executor(function, *args):
        return function(*args)

    api = Mock()
    api.authenticate_using_access_token.return_value = True
    api.get_year_data.return_value = {}
    api._meter_data = {}
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(async_add_executor_job=run_executor),
        api=api,
        entry=SimpleNamespace(data=data, options=options),
        access_token="",
        access_token_date_updated="",
        _insert_statistics=AsyncMock(return_value={"heating": []}),
        _insert_external_hourly_statistics=AsyncMock(),
    )

    await NovafosUpdateCoordinator._async_update_with_token(coordinator, "", "")

    if external:
        coordinator._insert_external_hourly_statistics.assert_awaited_once_with(
            {"heating": []}
        )
    else:
        coordinator._insert_external_hourly_statistics.assert_not_awaited()


@pytest.mark.asyncio
async def test_configure_preserves_token_when_changing_statistics_options():
    entry = SimpleNamespace(
        data={"use_grouped_sensors": True},
        options={
            "access_token": "saved-token",
            "access_token_date_updated": "2026-09-01T00:00:00",
        },
    )
    flow = OptionsFlowHandler(entry)
    flow.async_show_form = Mock(side_effect=lambda **kwargs: kwargs)
    flow.async_create_entry = Mock(side_effect=lambda **kwargs: kwargs)

    form = await flow.async_step_init()
    defaults = form["data_schema"]({})
    assert "use_grouped_sensors" not in defaults
    assert defaults["use_external_statistics"] is True

    result = await flow.async_step_init({**defaults, "use_external_statistics": True})
    assert result["data"]["access_token"] == "saved-token"
    assert result["data"]["access_token_date_updated"] == "2026-09-01T00:00:00"
    assert "use_grouped_sensors" not in result["data"]


@pytest.mark.asyncio
async def test_import_statistics_with_existing_sum_only_history(monkeypatch):
    async def run_executor(function, *args):
        return function(*args)

    api = Mock()
    api.get_meter_types.return_value = [{"type": "water"}, {"type": "heating"}]
    api.get_statistics.return_value = {
        "water": [{"DateFrom": "2026-09-26T00:00:00", "Value": 0.5}],
        "heating": [{"DateFrom": "2026-09-26T00:00:00", "Value": 2.0}],
    }
    hass = SimpleNamespace(
        async_add_executor_job=run_executor,
        config=SimpleNamespace(time_zone="Europe/Copenhagen"),
    )
    coordinator = SimpleNamespace(hass=hass, api=api, entry=SimpleNamespace(data={}))
    monkeypatch.setattr(
        coordinator_module,
        "get_instance",
        Mock(return_value=SimpleNamespace(async_add_executor_job=run_executor)),
    )
    monkeypatch.setattr(
        coordinator_module,
        "get_last_statistics",
        Mock(
            return_value={
                "sensor.novafos_water_statistics": [
                    {"start": 1790380800, "end": 1790384400}
                ],
                "sensor.novafos_heating_statistics": [
                    {"start": 1790380800, "end": 1790384400}
                ],
            }
        ),
    )
    monkeypatch.setattr(
        coordinator_module,
        "statistics_during_period",
        Mock(
            return_value={
                "sensor.novafos_water_statistics": [{"sum": 12.0}],
                "sensor.novafos_heating_statistics": [{"sum": 20.0}],
            }
        ),
    )
    import_statistics = Mock()
    monkeypatch.setattr(
        coordinator_module, "async_import_statistics", import_statistics
    )
    await NovafosUpdateCoordinator._insert_statistics(coordinator, debug=False)

    imports = {
        call.args[1]["statistic_id"]: (call.args[1], call.args[2])
        for call in import_statistics.call_args_list
    }
    assert len(imports) == 2
    for meter_type, unit_class, total in (
        ("water", "volume", 12.5),
        ("heating", "energy", 22.0),
    ):
        statistic_id = f"sensor.novafos_{meter_type}_statistics"
        metadata, statistics = imports[statistic_id]
        assert metadata["mean_type"] is StatisticMeanType.NONE
        assert metadata["unit_class"] == unit_class
        assert metadata["has_sum"] is True
        assert "mean" not in statistics[0]
        assert "max" not in statistics[0]
        assert "min" not in statistics[0]
        assert statistics[0]["sum"] == total
    assert all(
        description.state_class is SensorStateClass.TOTAL
        for description in HEATING_SENSOR_TYPES
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("meter_types", [("heating", "water"), ("water", "heating")])
@pytest.mark.parametrize("history", ["new", "existing", "mixed", "missing_sum"])
async def test_statistics_fetches_once_and_preserves_meter_history(
    monkeypatch, freezer, meter_types, history
):
    freezer.move_to("2026-10-08T12:00:00")

    async def run_executor(function, *args):
        return function(*args)

    api = Mock()
    api.get_meter_types.return_value = [
        {"type": meter_type} for meter_type in meter_types
    ]
    api.get_available_time_series_periods.return_value = datetime(2026, 10, 5)
    api.get_statistics.return_value = {
        meter_type: [
            {
                "DateFrom": f"2026-10-{day:02d}T00:00:00",
                "Value": 20.0 if meter_type == "heating" else 0.3,
            }
            for day in (5, 6, 7)
        ]
        for meter_type in meter_types
    }
    hass = SimpleNamespace(
        async_add_executor_job=run_executor,
        config=SimpleNamespace(time_zone="Europe/Copenhagen"),
    )
    coordinator = SimpleNamespace(hass=hass, api=api, entry=SimpleNamespace(data={}))

    def last_statistics(hass, count, statistic_id, hourly, types):
        meter_type = "water" if "water" in statistic_id else "heating"
        if history == "new" or (history == "mixed" and meter_type == "heating"):
            return {}
        start = datetime(2026, 10, 7 if meter_type == "water" else 6)
        return {
            statistic_id: [
                {
                    "start": start.timestamp(),
                    "end": (start + timedelta(hours=1)).timestamp(),
                }
            ]
        }

    def statistics_history(hass, start, end, ids, period, units, types):
        statistic_id = next(iter(ids))
        if history == "missing_sum" and "water" in statistic_id:
            return {}
        return {statistic_id: [{"sum": 10.0 if "water" in statistic_id else 100.0}]}

    monkeypatch.setattr(
        coordinator_module,
        "get_instance",
        Mock(return_value=SimpleNamespace(async_add_executor_job=run_executor)),
    )
    monkeypatch.setattr(coordinator_module, "get_last_statistics", last_statistics)
    monkeypatch.setattr(
        coordinator_module, "statistics_during_period", statistics_history
    )
    import_statistics = Mock()
    monkeypatch.setattr(
        coordinator_module, "async_import_statistics", import_statistics
    )

    hourly_statistics = await NovafosUpdateCoordinator._insert_statistics(
        coordinator, debug=False
    )

    api.get_statistics.assert_called_once_with(
        datetime(2026, 1, 1) if history == "missing_sum" else datetime(2026, 10, 5)
    )
    assert import_statistics.call_count == 2
    imports = {
        call.args[1]["statistic_id"]: (call.args[1], call.args[2])
        for call in import_statistics.call_args_list
    }
    for meter_type in meter_types:
        metadata, rows = imports[f"sensor.novafos_{meter_type}_statistics"]
        assert hourly_statistics[meter_type] == rows
        existing = history != "new" and not (
            (history == "mixed" and meter_type == "heating")
            or (history == "missing_sum" and meter_type == "water")
        )
        expected_days = [6, 7] if existing and meter_type == "water" else [5, 6, 7]
        value = 0.3 if meter_type == "water" else 20.0
        baseline = (10.0 if meter_type == "water" else 100.0) if existing else 0.0
        assert [row["start"].day for row in rows] == expected_days
        assert [row["state"] for row in rows] == [value] * len(expected_days)
        assert [row["sum"] for row in rows] == pytest.approx(
            [baseline + value * index for index in range(1, len(expected_days) + 1)]
        )
        assert metadata["unit_of_measurement"] == (
            "m³" if meter_type == "water" else "kWh"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("day", "hour_count"),
    [(date(2026, 3, 29), 23), (date(2026, 10, 25), 25)],
)
async def test_external_hourly_statistics_backfill_handles_dst(
    monkeypatch, day, hour_count
):
    async def run_executor(function, *args):
        return function(*args)

    timezone_local = ZoneInfo("Europe/Copenhagen")
    day_start = datetime.combine(day, datetime.min.time(), timezone_local)
    next_day_start = datetime.combine(
        day + timedelta(days=1), datetime.min.time(), timezone_local
    )
    start_utc = day_start.astimezone(timezone.utc)
    next_start_utc = next_day_start.astimezone(timezone.utc)

    def hourly_rows(value):
        return [
            {
                "start": (start_utc + timedelta(hours=hour)).timestamp(),
                "state": value,
                "sum": round((hour + 1) * value, 3),
            }
            for hour in range(hour_count)
        ]

    history = {
        "sensor.novafos_water_statistics": hourly_rows(0.1),
        "sensor.novafos_heating_statistics": hourly_rows(2.0)[:-1],
    }
    hass = SimpleNamespace(config=SimpleNamespace(time_zone="Europe/Copenhagen"))
    api = Mock()
    api.get_meter_types.return_value = [{"type": "water"}, {"type": "heating"}]
    coordinator = SimpleNamespace(hass=hass, api=api, entry=SimpleNamespace(data={}))
    monkeypatch.setattr(
        coordinator_module,
        "get_instance",
        Mock(return_value=SimpleNamespace(async_add_executor_job=run_executor)),
    )
    monkeypatch.setattr(
        coordinator_module,
        "get_last_statistics",
        Mock(return_value={}),
    )
    query = Mock(
        side_effect=lambda hass, start, end, ids, period, units, types: {
            statistic_id: history[statistic_id] for statistic_id in ids
        }
    )
    monkeypatch.setattr(coordinator_module, "statistics_during_period", query)
    recorder = Mock()
    monkeypatch.setattr(
        recorder_statistics, "get_instance", Mock(return_value=recorder)
    )
    monkeypatch.setattr(
        coordinator_module,
        "async_add_external_statistics",
        recorder_statistics.async_add_external_statistics,
    )

    await NovafosUpdateCoordinator._insert_external_hourly_statistics(coordinator)

    assert recorder.async_import_statistics.call_count == 2
    metadata, rows = recorder.async_import_statistics.call_args_list[0].args[:2]
    assert valid_statistic_id(metadata["statistic_id"])
    assert metadata["statistic_id"] == "novafos:water_hourly_consumption"
    assert metadata["source"] == "novafos"
    assert metadata["mean_type"] is StatisticMeanType.ARITHMETIC
    assert metadata["has_sum"] is True
    assert metadata["unit_class"] == "volume"
    assert len(rows) == hour_count
    assert rows[0] == {
        "start": start_utc,
        "min": 0.1,
        "max": 0.1,
        "mean": 0.1,
        "sum": 0.1,
    }
    assert rows[-1]["start"] == next_start_utc - timedelta(hours=1)
    assert rows[-1]["sum"] == round(hour_count * 0.1, 3)
    heating_metadata, heating_rows = recorder.async_import_statistics.call_args_list[
        1
    ].args[:2]
    assert heating_metadata["statistic_id"] == "novafos:heating_hourly_consumption"
    assert len(heating_rows) == hour_count - 1


@pytest.mark.asyncio
async def test_estimated_water_caps_and_holds_after_restore(
    async_setup_recorder_instance, hass, monkeypatch
):
    recorder = await async_setup_recorder_instance(hass)
    hass.config.time_zone = "Europe/Copenhagen"
    confirmed = datetime(2026, 1, 1, 6, tzinfo=timezone.utc)
    hour = timedelta(hours=1)
    statistic_id = "sensor.novafos_water_statistics"
    metadata = StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name=None,
        source="recorder",
        statistic_id=statistic_id,
        unit_class="volume",
        unit_of_measurement="m³",
    )

    async def import_rows(rows):
        recorder_statistics.async_import_statistics(hass, metadata, rows)
        await hass.async_add_executor_job(recorder.block_till_done)

    def new_sensor():
        sensor = estimated_water.EstimatedWaterSensor("Novafos", {})
        sensor.entity_id = "sensor.novafos_estimated_water_meter"
        sensor.hass = hass
        return sensor

    now = confirmed + 96 * hour
    monkeypatch.setattr(estimated_water.dt_util, "utcnow", lambda: now)
    monkeypatch.setattr(estimated_water, "async_track_time_interval", Mock())
    sensor = new_sensor()
    await sensor.async_added_to_hass()
    assert sensor.native_value is None

    await import_rows([StatisticData(start=confirmed - hour, state=0.0, sum=100.0)])
    await sensor._async_update_estimate(now)
    assert sensor.native_value == 100.0
    await import_rows(
        [
            StatisticData(
                start=confirmed + (index - 168) * hour,
                state=float(index % 24 == 0),
                sum=float(94 + index // 24),
            )
            for index in range(168)
        ]
    )
    await sensor._async_update_estimate(confirmed + 25 * hour)
    assert sensor.native_value == 102.0
    await sensor._async_update_estimate(now)
    assert sensor.native_value == 103.0
    assert sensor.extra_state_attributes["confirmed_through"] == confirmed.isoformat()

    # The new reading revises the prediction down. Later predictions must not
    # release the hold, even if they exceed the floor.
    await import_rows([StatisticData(start=confirmed + 71 * hour, state=0.0, sum=101.0)])
    await sensor._async_update_estimate(now)
    assert sensor.native_value == 103.0
    assert sensor.extra_state_attributes["holding_for_confirmed_total"]

    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(
                    sensor.entity_id,
                    str(sensor.native_value),
                    sensor.extra_state_attributes,
                ),
                sensor.extra_restore_state_data.as_dict(),
            )
        ],
    )
    now = confirmed + 144 * hour
    sensor = new_sensor()
    await sensor.async_added_to_hass()
    assert sensor.native_value == 103.0
    assert sensor.extra_state_attributes["holding_for_confirmed_total"]

    await import_rows([StatisticData(start=now - 25 * hour, state=3.0, sum=104.0)])
    await sensor._async_update_estimate(now)
    assert sensor.native_value >= 104.0
    assert not sensor.extra_state_attributes["holding_for_confirmed_total"]


@pytest.mark.asyncio
@pytest.mark.parametrize("authenticated", [True, False])
async def test_external_hourly_statistics_recorder_roundtrip(
    async_setup_recorder_instance, hass, authenticated
):
    recorder = await async_setup_recorder_instance(hass)
    start = datetime(2026, 9, 21, tzinfo=ZoneInfo(hass.config.time_zone)).astimezone(
        timezone.utc
    )
    hourly_id = "sensor.novafos_water_statistics"
    statistic_id = "novafos:water_hourly_consumption"
    hourly_metadata = StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name=None,
        source="recorder",
        statistic_id=hourly_id,
        unit_class="volume",
        unit_of_measurement="m³",
    )
    recorder_statistics.async_import_statistics(
        hass,
        hourly_metadata,
        [
            StatisticData(
                start=start + timedelta(hours=hour),
                state=1.0 if hour < 24 else 2.0,
                sum=hour + 1 if hour < 24 else 24 + (hour - 23) * 2,
            )
            for hour in range(24 if authenticated else 48)
        ],
    )
    await hass.async_add_executor_job(recorder.block_till_done)

    api = Mock()
    api.authenticate_using_access_token.return_value = authenticated
    api.get_dummy_data.return_value = {}
    api.get_year_data.return_value = {}
    api._meter_data = {}
    fetched = {
        "water": [
            StatisticData(
                start=start + timedelta(hours=hour),
                state=2.0,
                sum=24 + (hour - 23) * 2,
            )
            for hour in range(24, 48)
        ]
    }
    coordinator = SimpleNamespace(
        hass=hass,
        api=api,
        entry=SimpleNamespace(data={"use_grouped_sensors": False}, options={}),
        access_token="",
        access_token_date_updated="",
        _insert_statistics=AsyncMock(return_value=fetched),
    )

    async def insert_external(hourly_statistics=None):
        await NovafosUpdateCoordinator._insert_external_hourly_statistics(
            coordinator, hourly_statistics
        )

    coordinator._insert_external_hourly_statistics = insert_external
    await NovafosUpdateCoordinator._async_update_with_token(coordinator, "", "")
    await hass.async_add_executor_job(recorder.block_till_done)
    assert coordinator._insert_statistics.await_count == int(authenticated)
    api.get_meter_types.assert_not_called()
    api.get_statistics.assert_not_called()

    internal = await recorder.async_add_executor_job(
        recorder_statistics.statistics_during_period,
        hass,
        start,
        None,
        {hourly_id},
        "hour",
        None,
        {"state", "sum"},
    )
    assert len(internal[hourly_id]) == (24 if authenticated else 48)

    result = await hass.async_add_executor_job(
        recorder_statistics.statistics_during_period,
        hass,
        start,
        None,
        {statistic_id},
        "week",
        None,
        {"min", "mean", "max", "sum"},
    )
    assert result[statistic_id][0]["min"] == 1.0
    assert result[statistic_id][0]["mean"] == 1.5
    assert result[statistic_id][0]["max"] == 2.0
    assert result[statistic_id][0]["sum"] == 72.0

    for period in ("week", "month", "year"):
        aggregate = await hass.async_add_executor_job(
            recorder_statistics.statistics_during_period,
            hass,
            start,
            None,
            {statistic_id},
            period,
            None,
            {"min", "mean", "max", "sum", "change"},
        )
        assert len(aggregate[statistic_id]) == 1
        assert aggregate[statistic_id][0]["min"] == 1.0
        assert aggregate[statistic_id][0]["mean"] == 1.5
        assert aggregate[statistic_id][0]["max"] == 2.0
        assert aggregate[statistic_id][0]["sum"] == 72.0
        assert aggregate[statistic_id][0]["change"] == 72.0

    hourly = await hass.async_add_executor_job(
        recorder_statistics.statistics_during_period,
        hass,
        start,
        None,
        {statistic_id},
        "hour",
        None,
        {"min", "mean", "max", "sum"},
    )
    assert len(hourly[statistic_id]) == 48
    assert hourly[statistic_id][0]["min"] == 1.0
    assert hourly[statistic_id][-1]["max"] == 2.0
    assert hourly[statistic_id][-1]["sum"] == 72.0

    daily = await hass.async_add_executor_job(
        recorder_statistics.statistics_during_period,
        hass,
        start,
        None,
        {statistic_id},
        "day",
        None,
        {"min", "mean", "max", "sum", "change"},
    )
    assert [row["min"] for row in daily[statistic_id]] == [1.0, 2.0]
    assert [row["mean"] for row in daily[statistic_id]] == [1.0, 2.0]
    assert [row["max"] for row in daily[statistic_id]] == [1.0, 2.0]
    assert [row["sum"] for row in daily[statistic_id]] == [24.0, 72.0]
    assert [row["change"] for row in daily[statistic_id]] == [24.0, 48.0]
    assert daily[statistic_id][1]["change"] == 48.0

    recorder_statistics.async_import_statistics(
        hass,
        hourly_metadata,
        [StatisticData(start=start + timedelta(hours=47), state=2.5, sum=72.5)],
    )
    await hass.async_add_executor_job(recorder.block_till_done)
    await NovafosUpdateCoordinator._insert_external_hourly_statistics(coordinator)
    await hass.async_add_executor_job(recorder.block_till_done)
    corrected = await hass.async_add_executor_job(
        recorder_statistics.statistics_during_period,
        hass,
        start,
        None,
        {statistic_id},
        "week",
        None,
        {"min", "mean", "max", "sum"},
    )
    assert len(corrected[statistic_id]) == 1
    assert corrected[statistic_id][0]["min"] == 1.0
    assert corrected[statistic_id][0]["mean"] == pytest.approx(72.5 / 48)
    assert corrected[statistic_id][0]["max"] == 2.5
    assert corrected[statistic_id][0]["sum"] == 72.5


@pytest.mark.asyncio
async def test_external_consumption_trends_across_calendar_boundaries(
    async_setup_recorder_instance, hass
):
    recorder = await async_setup_recorder_instance(hass)
    start = datetime(2023, 12, 31, tzinfo=ZoneInfo(hass.config.time_zone)).astimezone(
        timezone.utc
    )
    hourly_id = "sensor.novafos_water_statistics"
    statistic_id = "novafos:water_hourly_consumption"
    recorder_statistics.async_import_statistics(
        hass,
        StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=None,
            source="recorder",
            statistic_id=hourly_id,
            unit_class="volume",
            unit_of_measurement="m³",
        ),
        [
            StatisticData(
                start=start + timedelta(hours=hour),
                state=1.0 if hour < 24 else 2.0,
                sum=hour + 1 if hour < 24 else 24 + (hour - 23) * 2,
            )
            for hour in range(48)
        ],
    )
    await hass.async_add_executor_job(recorder.block_till_done)
    coordinator = SimpleNamespace(hass=hass, entry=SimpleNamespace(data={}))
    await NovafosUpdateCoordinator._insert_external_hourly_statistics(coordinator)
    await hass.async_add_executor_job(recorder.block_till_done)

    for period in ("day", "week", "month", "year"):
        result = await hass.async_add_executor_job(
            recorder_statistics.statistics_during_period,
            hass,
            start,
            None,
            {statistic_id},
            period,
            None,
            {"change"},
        )
        assert [row["change"] for row in result[statistic_id]] == [24.0, 48.0]
