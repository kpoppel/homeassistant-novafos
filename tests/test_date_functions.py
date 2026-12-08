import datetime
import zoneinfo


def test_local_to_utc(novafos):
    """Convert a local time to UTC time including timezone and summer(DST)/winter time offsets."""
    isostr = datetime.datetime.fromisoformat("2024-01-16T22:35:45")
    assert novafos._local_to_utc(isostr).tzinfo == zoneinfo.ZoneInfo("UTC")
    assert novafos._local_to_utc(isostr).isoformat() == "2024-01-16T21:35:45+00:00"


def test_utc_to_isostr(novafos):
    """Convert a UTC time object to ISO time string."""
    utc_time = datetime.datetime(2014, 11, 22, 12, 38, 34, tzinfo=datetime.timezone.utc)
    assert novafos._utc_to_isostr(utc_time) == "2014-11-22T12:38:34Z"
