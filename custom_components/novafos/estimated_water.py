"""Optional estimated cumulative water consumption from imported hourly data."""

from collections import defaultdict
from collections.abc import Mapping
from datetime import datetime, timedelta
from math import isfinite
from statistics import fmean
from typing import Any

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import get_last_statistics
from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorStateClass,
)
from homeassistant.const import UnitOfVolume
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .const import DOMAIN, meter_statistics_key

_HOUR = timedelta(hours=1)
_HISTORY_HOURS = 28 * 24
_MIN_PROFILE_HOURS = 7 * 24
_FORECAST_LIMIT = 72 * _HOUR


class EstimatedWaterSensor(RestoreSensor):
    """Keep a monotonic estimate separate from the historical water statistics."""

    _attr_device_class = SensorDeviceClass.WATER
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfVolume.CUBIC_METERS
    _attr_suggested_display_precision = 3
    _attr_entity_registry_enabled_default = False
    _attr_should_poll = False

    def __init__(self, name: str, entry_data: Mapping[str, Any]) -> None:
        """Identify the estimate and its confirmed Recorder series."""
        meter_key = meter_statistics_key(entry_data, "water")
        self._statistic_id = f"sensor.{DOMAIN}_{meter_key}_statistics"
        self._attr_name = f"{name} Estimated water meter"
        self._attr_unique_id = f"{meter_key}-estimated_water"
        self._estimate: float | None = None
        self._attributes: dict[str, Any] = {}
        self._holding = False

    @property
    def native_value(self) -> float | None:
        return self._estimate

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self._attributes

    async def async_added_to_hass(self) -> None:
        """Restore the published floor before looking at new history."""
        await super().async_added_to_hass()
        restored = await self.async_get_last_sensor_data()
        if (
            restored
            and isinstance(restored.native_value, (float, int))
            and isfinite(restored.native_value)
        ):
            self._estimate = float(restored.native_value)
        if last_state := await self.async_get_last_state():
            self._holding = (
                last_state.attributes.get("holding_for_confirmed_total") is True
            )
        self._attributes = {"holding_for_confirmed_total": self._holding}
        await self._async_update_estimate(dt_util.utcnow())
        self.async_on_remove(
            async_track_time_interval(self.hass, self._async_tick, _HOUR)
        )

    async def _async_tick(self, now: datetime) -> None:
        await self._async_update_estimate(now)
        self.async_write_ha_state()

    async def _async_update_estimate(self, now: datetime) -> None:
        history = await get_instance(self.hass).async_add_executor_job(
            get_last_statistics,
            self.hass,
            _HISTORY_HOURS,
            self._statistic_id,
            False,
            {"state", "sum"},
        )
        samples: list[tuple[datetime, float, float]] = []
        for row in history.get(self._statistic_id, []):
            start, total, volume = row.get("start"), row.get("sum"), row.get("state")
            if total is None or volume is None or start is None:
                continue
            end = datetime.fromtimestamp(start, dt_util.UTC) + _HOUR
            if end <= now and isfinite(total) and isfinite(volume):
                samples.append((end, total, volume))
        if not samples:
            return

        confirmed_through, confirmed, _ = max(samples, key=lambda sample: sample[0])
        confirmed = round(confirmed, 6)
        tz = dt_util.get_time_zone(self.hass.config.time_zone) or dt_util.UTC
        buckets: dict[int, list[float]] = defaultdict(list)
        for end, _, volume in samples:
            if end > confirmed_through - _HISTORY_HOURS * _HOUR and volume >= 0:
                buckets[(end - _HOUR).astimezone(tz).hour].append(volume)

        forecast = 0.0
        hours = sum(map(len, buckets.values()))
        if hours >= _MIN_PROFILE_HOURS:
            hourly_rate = {hour: fmean(volumes) for hour, volumes in buckets.items()}
            average_rate = fmean(
                volume for volumes in buckets.values() for volume in volumes
            )
            limit = min(now, confirmed_through + _FORECAST_LIMIT)
            start = confirmed_through
            while start < limit:
                fraction = min(_HOUR, limit - start) / _HOUR
                rate = hourly_rate.get(start.astimezone(tz).hour, average_rate)
                forecast += rate * fraction
                start += _HOUR

        estimate = round(confirmed + forecast, 6)
        previous = self._estimate
        if previous is not None:
            self._holding = confirmed < previous and (
                self._holding or estimate < previous
            )
            if self._holding:
                estimate = previous
        self._estimate = estimate
        self._attributes = {
            "confirmed_through": confirmed_through.isoformat(),
            "estimated_volume": round(estimate - confirmed, 6),
            "holding_for_confirmed_total": self._holding,
        }
