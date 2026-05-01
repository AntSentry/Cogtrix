"""Tests for src/tools/datetime_tool.py — parse_date ISO 8601 support."""

from src.tools.datetime_tool import parse_date


class TestParseDate:
    def test_iso_8601_basic(self) -> None:
        result = parse_date("2026-05-01T14:30:00")
        assert "2026-05-01 14:30:00" in result

    def test_iso_8601_date_only(self) -> None:
        result = parse_date("2026-05-01")
        assert "2026-05-01" in result

    def test_iso_8601_with_microseconds(self) -> None:
        result = parse_date("2026-05-01T14:30:00.123456")
        assert "2026-05-01 14:30:00" in result

    def test_standard_format_still_works(self) -> None:
        result = parse_date("2026-05-01 14:30:00")
        assert "2026-05-01 14:30:00" in result

    def test_invalid_date_returns_error(self) -> None:
        result = parse_date("not a date")
        assert "Error" in result
