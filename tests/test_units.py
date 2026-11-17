from sgbrowser.units import format_bytes, format_percent


def test_format_bytes():
    assert format_bytes(0) == "0 B"
    assert format_bytes(999) == "999 B"
    assert format_bytes(1000) == "1.00 KB"
    assert format_bytes(412_500_000_000) == "412.50 GB"
    assert format_bytes(7_310_000_000_000) == "7.31 TB"
    assert format_bytes(10**16) == "10.00 PB"
    assert format_bytes(None) == "unlimited"


def test_format_percent():
    assert format_percent(7_310, 10_000) == "73%"
    assert format_percent(5, None) == "–"
    assert format_percent(5, 0) == "–"
    assert format_percent(12_000, 10_000) == "120%"
