import pytest
from datetime import datetime
from unittest.mock import Mock
from custom_components.novafos.pynovafos.novafos import Novafos


def test_statistics_without_start_date_does_not_fetch(mocker, novafos):
    mock_post = mocker.patch("requests.post")
    assert novafos.get_statistics(from_date=None) == {}
    mock_post.assert_not_called()


@pytest.mark.parametrize(
    "meter_types", [("heating", "water"), ("water", "heating"), ("water",)]
)
def test_statistics_separates_meters_and_replaces_previous_fetch(meter_types, freezer):
    freezer.move_to("2026-10-08T12:00:00")
    api = Novafos(timezone="Europe/Copenhagen")
    api._meter_data = {meter_type: [] for meter_type in meter_types}
    api._meter_data_extra = {meter_type: [] for meter_type in meter_types}
    values = {"heating": 20.0, "water": 0.3}

    def time_series(dateFrom, dateTo, zoomLevel):
        return [
            {
                "type": meter_type,
                "Data": [{"DateFrom": dateFrom, "Value": values[meter_type]}],
                "Extra": {
                    "Sum": values[meter_type],
                    "Avg": values[meter_type],
                    "Max": values[meter_type],
                    "Min": values[meter_type],
                    "LastValidDate": dateTo,
                },
            }
            for meter_type in meter_types
        ]

    api._get_all_consumption_timeseries = Mock(side_effect=time_series)
    for from_date, expected_days in (
        (datetime(2026, 10, 5), 3),
        (datetime(2026, 10, 5), 3),
        (datetime(2026, 10, 7), 1),
        (datetime(2026, 10, 8), 0),
    ):
        data = api.get_statistics(from_date)
        for meter_type in meter_types:
            rows = data[meter_type]
            assert len(rows) == expected_days
            assert len({row["DateFrom"] for row in rows}) == expected_days
            assert [row["Value"] for row in rows] == [
                values[meter_type]
            ] * expected_days
            assert sum(row["Value"] for row in rows) == pytest.approx(
                expected_days * values[meter_type]
            )
            assert len(api._meter_data_extra[meter_type]) == expected_days
            assert all(
                extra["Sum"] == values[meter_type]
                for extra in api._meter_data_extra[meter_type]
            )


@pytest.mark.parametrize("meter_types", [("heating", "water"), ("water", "heating")])
def test_statistics_preserves_other_meter_and_retries_empty_day(
    meter_types, freezer, monkeypatch
):
    freezer.move_to("2026-10-25T12:00:00")
    api = Novafos(timezone="Europe/Copenhagen")
    api._active_meters = [
        {
            "type": meter_type,
            "InstallationId": 1,
            "MeasurementPointId": index,
            "Unit": {},
        }
        for index, meter_type in enumerate(meter_types)
    ]
    api._meter_data = {meter_type: [] for meter_type in meter_types}
    api._meter_data_extra = {meter_type: [] for meter_type in meter_types}
    from_date = datetime(2026, 10, 23)
    delayed_date = api._utc_to_isostr(api._local_to_utc(datetime(2026, 10, 24)))
    values = {"heating": 20.0, "water": 0.3}
    water_available = False

    def response(url, *, json, headers, timeout):
        meter_type = meter_types[json["MeasurementPointId"]]
        missing = (
            meter_type == "water"
            and json["DateFrom"] == delayed_date
            and not water_available
        )
        payload = {
            "SheetName": None,
            "Series": []
            if missing
            else [
                {
                    "Data": [
                        {
                            "DateFrom": json["DateFrom"],
                            "DateTo": json["DateTo"],
                            "Value": values[meter_type],
                        }
                    ]
                }
            ],
            **{
                name: None if missing else {"Value": values[meter_type]}
                for name in ("Total", "Average", "Maximum", "Minimum")
            },
        }
        return Mock(json=Mock(return_value=payload))

    post = Mock(side_effect=response)
    monkeypatch.setattr("requests.post", post)

    for available, expected_water_days in ((False, 1), (True, 2), (True, 2)):
        water_available = available
        data = api.get_statistics(from_date)
        assert post.call_count == 4
        post.reset_mock()
        for meter_type, expected_days in (
            ("heating", 2),
            ("water", expected_water_days),
        ):
            rows = data[meter_type]
            assert len(rows) == expected_days
            assert len({row["DateFrom"] for row in rows}) == expected_days
            assert [row["Value"] for row in rows] == [
                values[meter_type]
            ] * expected_days
            assert len(api._meter_data_extra[meter_type]) == expected_days
            assert all(
                extra["Sum"] == values[meter_type]
                for extra in api._meter_data_extra[meter_type]
            )
