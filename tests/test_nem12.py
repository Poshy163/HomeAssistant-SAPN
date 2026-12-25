"""NEM12 parser leniency (the header checks SAPN's portal download fails) and quality flags."""

from datetime import date, datetime

import pytest

from custom_components.sapn.nem12 import Nem12Error, nem12_days, parse_nem12

E1 = "200,2001234567,E1B1,E1,E1,N1,900000001,kWh,30,"
Q1 = "200,2001234567,E1Q1,Q1,Q1,N1,900000001,kVArh,30,"


def channel_values(text: str) -> dict:
    return {(c.nmi, c.suffix): c.values for c in parse_nem12(text)}


def nem12(*rows: str) -> str:
    return "\n".join(["100,NEM12,202611210000,SAPN,GLOBIRD", *rows, "900"]) + "\n"


def day300(day: str, quality: str, value: str = "0.1") -> str:
    return f"300,{day},{','.join([value] * 48)},{quality},,,{day}235959,"


def imports(text: str) -> dict[date, list[float | None]]:
    return {day: entry["imp"] for day, entry in nem12_days(parse_nem12(text), "2001234567").items()}


def test_null_quality_day_is_left_out():
    days = imports(nem12(E1, day300("20261119", "N", "0"), day300("20261120", "A")))
    assert date(2026, 11, 19) not in days
    assert days[date(2026, 11, 20)] == [0.1] * 48


def test_null_400_range_is_missing_and_the_rest_kept():
    """Under a V record, 400 ranges are 1-based and inclusive: 41-48 is 19:30 onwards."""
    text = nem12(E1, day300("20261120", "V"), "400,1,20,A,,", "400,21,40,E52,,", "400,41,48,N,,")
    day = imports(text)[date(2026, 11, 20)]
    assert day[:40] == [0.1] * 40
    assert day[40:] == [None] * 8
    values = channel_values(text)[("2001234567", "E1")]
    assert max(values) == datetime(2026, 11, 20, 19, 30)


def test_400_after_a_skipped_channel_does_not_touch_the_previous_one():
    text = nem12(E1, day300("20261120", "A"), Q1, day300("20261120", "V"), "400,1,48,N,,")
    assert imports(text)[date(2026, 11, 20)] == [0.1] * 48


def test_dashboard_rows_carry_an_extra_number_before_the_quality_flag():
    """The Energy Dashboard's CSV writes 48 readings, one extra number, then the flag."""
    row = f"300,20261123,{','.join(['0.1'] * 48)},1.8240,A,,,20261124022527"
    assert imports(nem12(E1, row))[date(2026, 11, 23)] == [0.1] * 48
    nulled = f"300,20261123,{','.join(['0'] * 48)},0.0000,N,,,20261124022527"
    assert date(2026, 11, 23) not in imports(nem12(E1, nulled))


def test_malformed_400_is_rejected():
    with pytest.raises(Nem12Error, match="400"):
        parse_nem12(nem12(E1, day300("20261120", "V"), "400,one,48,N,,"))


def test_file_without_header_reads_as_nem12(nem12_text):
    lines = nem12_text.splitlines(keepends=True)
    assert lines[0].startswith("100,")
    expected = channel_values(nem12_text)
    assert expected
    assert channel_values("".join(lines[1:])) == expected


def test_byte_order_mark_is_ignored(nem12_text):
    assert channel_values("\ufeff" + nem12_text) == channel_values(nem12_text)


@pytest.mark.parametrize(
    ("text", "message"),
    [("", "empty"), ("<!DOCTYPE html>\n<html></html>\n", "no 100 or 200 record")],
)
def test_non_nem12_is_rejected(text, message):
    with pytest.raises(Nem12Error, match=message):
        parse_nem12(text)


E2 = "200,2001234567,E1E2B1,E2,E2,N1,900000002,kWh,30,"
B1 = "200,2001234567,E1E2B1,B1,B1,N1,900000001,kWh,30,"
DAY = date(2026, 11, 20)


@pytest.mark.parametrize("named", ["E2", " e2 "])
def test_the_controlled_load_register_is_kept_apart(named):
    text = nem12(E1, day300("20261120", "A"), E2, day300("20261120", "A", "0.5"), B1, day300("20261120", "A", "0.2"))
    day = nem12_days(parse_nem12(text), "2001234567", named)[DAY]
    assert day == {"step": 30, "imp": [0.1] * 48, "exp": [0.2] * 48, "cl": [0.5] * 48}


def test_every_other_register_counts_as_normal_use():
    text = nem12(E1, day300("20261120", "A"), E2, day300("20261120", "A", "0.5"))
    day = nem12_days(parse_nem12(text), "2001234567")[DAY]
    assert "cl" not in day and day["exp"] == [None] * 48
    assert day["imp"] == pytest.approx([0.6] * 48)


def test_registers_of_different_interval_lengths_line_up():
    """A 5-minute meter beside a half-hourly hot water one: its kWh are spread evenly."""
    fine = "200,2001234567,E1E2,E1,E1,N1,900000001,kWh,5,"
    for rows in (
        (E2, day300("20261120", "A", "0.6"), fine, f"300,20261120,{','.join(['0.01'] * 288)},A,,,"),
        (fine, f"300,20261120,{','.join(['0.01'] * 288)},A,,,", E2, day300("20261120", "A", "0.6")),
    ):
        day = nem12_days(parse_nem12(nem12(*rows)), "2001234567", "E2")[DAY]
        assert day["step"] == 5 and day["imp"] == [0.01] * 288
        assert day["cl"] == pytest.approx([0.1] * 288)


def test_other_meters_in_the_file_are_ignored():
    other = "200,2009999999,E1,E1,E1,N1,900000009,kWh,30,"
    text = nem12(other, day300("20261120", "A", "9"), E1, day300("20261120", "A"))
    assert imports(text)[DAY] == [0.1] * 48
    with pytest.raises(Nem12Error, match="No energy data for NMI"):
        nem12_days(parse_nem12(nem12(other, day300("20261120", "A"))), "2001234567")
