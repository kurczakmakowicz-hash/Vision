import pytest

from pokerbank.money import MoneyError, format_amount, format_signed, parse_amount


@pytest.mark.parametrize(
    "text, minor",
    [("50", 5000), ("50.5", 5050), ("50,50", 5050), (" 1 000 ", 100000), ("0.01", 1), ("12.34", 1234)],
)
def test_parse(text, minor):
    assert parse_amount(text) == minor


@pytest.mark.parametrize("text", ["", "abc", "-5", "1.234", "1e3", "5.", ".5", "0", "0.00", "99999999999", "1.2.3"])
def test_parse_rejects(text):
    with pytest.raises(MoneyError):
        parse_amount(text)


def test_parse_zero_when_allowed():
    assert parse_amount("0", allow_zero=True) == 0


def test_parse_has_no_float_rounding():
    # 0.29 * 100 is 28.999999999999996 in floats.
    assert parse_amount("0.29") == 29
    assert parse_amount("1.15") == 115


def test_format():
    assert format_amount(0) == "0.00"
    assert format_amount(1050) == "10.50"
    assert format_amount(-1050) == "-10.50"
    assert format_amount(123456789) == "1 234 567.89"
    assert format_signed(500) == "+5.00"
    assert format_signed(-500) == "-5.00"
