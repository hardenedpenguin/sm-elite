"""Forecast helpers: location parsing, WMO labels, daily packaging, demo payload."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from smelite import forecast


class ForecastHelperTests(unittest.TestCase):
    def test_placeholder_wx_code_is_skipped(self):
        self.assertIn("00000", forecast.PLACEHOLDER_CODES)

    def test_parse_coords(self):
        self.assertEqual(forecast._parse_coords("29.42, -95.26"), (29.42, -95.26))
        self.assertIsNone(forecast._parse_coords("77511"))
        self.assertIsNone(forecast._parse_coords("91,0"))

    def test_wmo_label(self):
        self.assertEqual(forecast._wmo_label(0), "Clear")
        self.assertEqual(forecast._wmo_label(95), "Thunder")
        self.assertEqual(forecast._wmo_label("nope"), "—")

    def test_read_node_info(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "node_info.ini"
            path.write_text(
                "[general]\nWX_CODE = 77511\nWX_LOCATION = Alvin, Texas\nTEMP_UNIT = F\n",
                encoding="utf-8",
            )
            info = forecast._read_node_info(path)
            self.assertEqual(info["wx_code"], "77511")
            self.assertEqual(info["wx_location"], "Alvin, Texas")
            self.assertEqual(info["temp_unit"], "F")

    def test_daily_days_packs_seven(self):
        daily = {
            "time": [f"2026-12-{day:02d}" for day in range(14, 21)],
            "temperature_2m_max": [70, 71, 72, 73, 74, 75, 76],
            "temperature_2m_min": [50, 51, 52, 53, 54, 55, 56],
            "weathercode": [0, 1, 2, 3, 61, 80, 95],
        }
        days = forecast._daily_days(daily)
        self.assertEqual(len(days), 7)
        self.assertEqual(days[0]["high"], 70)
        self.assertEqual(days[0]["label"], "Clear")
        self.assertEqual(days[-1]["label"], "Thunder")

    def test_demo_forecast(self):
        import asyncio

        payload = asyncio.run(forecast.fetch_forecast(demo=True))
        self.assertTrue(payload["ok"])
        self.assertEqual(len(payload["days"]), 7)
        self.assertEqual(payload["source"], "demo")

    def test_missing_weather_config_returns_empty(self):
        import asyncio

        forecast._cache.clear()
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.ini"
            with mock.patch.object(forecast, "_geocode", mock.AsyncMock(return_value=None)):
                payload = asyncio.run(forecast.fetch_forecast(node_info=missing, demo=False))
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["days"], [])

    def test_nws_days_folds_day_and_night(self):
        periods = [
            {
                "startTime": "2026-12-14T06:00:00-06:00",
                "isDaytime": True,
                "temperature": 72,
                "temperatureUnit": "F",
                "shortForecast": "Partly Cloudy",
            },
            {
                "startTime": "2026-12-14T18:00:00-06:00",
                "isDaytime": False,
                "temperature": 54,
                "temperatureUnit": "F",
                "shortForecast": "Clear",
            },
            {
                "startTime": "2026-12-15T06:00:00-06:00",
                "isDaytime": True,
                "temperature": 68,
                "temperatureUnit": "F",
                "shortForecast": "Showers",
            },
        ]
        days = forecast._nws_days(periods, "F")
        self.assertEqual(len(days), 2)
        self.assertEqual(days[0], {"date": "2026-12-14", "high": 72, "low": 54, "label": "Partly Cloudy", "code": None})
        self.assertEqual(days[1]["high"], 68)
        self.assertIsNone(days[1]["low"])
        self.assertEqual(days[1]["label"], "Showers")

    def test_nws_single_night_period_has_no_fake_high(self):
        periods = [
            {
                "startTime": "2026-12-14T18:00:00-06:00",
                "isDaytime": False,
                "temperature": 48,
                "temperatureUnit": "F",
                "shortForecast": "Clear",
            },
        ]
        days = forecast._nws_days(periods, "F")
        self.assertEqual(days, [{"date": "2026-12-14", "high": None, "low": 48, "label": "Clear", "code": None}])

    def test_coordinate_location_is_not_echoed_to_clients(self):
        import asyncio

        forecast._cache.clear()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "node_info.ini"
            path.write_text(
                "[general]\nWX_CODE = 29.42,-95.26\nTEMP_UNIT = F\n",
                encoding="utf-8",
            )
            sample = [{"date": "2026-12-14", "high": 70, "low": 50, "label": "Sunny", "code": None}]
            with mock.patch.object(
                forecast, "_fetch_open_meteo", mock.AsyncMock(return_value=sample)
            ):
                payload = asyncio.run(forecast.fetch_forecast(node_info=path, demo=False))
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["location"], "")
        self.assertIsNone(forecast._parse_coords(payload["location"] or ""))

    def test_normalize_provider(self):
        self.assertEqual(forecast.normalize_provider("nws"), "nws")
        self.assertEqual(forecast.normalize_provider("Open-Meteo"), "open-meteo")
        self.assertEqual(forecast.normalize_provider("nope"), "open-meteo")

    def test_provider_nws_does_not_call_open_meteo(self):
        import asyncio

        forecast._cache.clear()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "node_info.ini"
            path.write_text(
                "[general]\nWX_CODE = 29.42,-95.26\nWX_LOCATION = Alvin, Texas\nTEMP_UNIT = F\n",
                encoding="utf-8",
            )
            nws_days = [
                {"date": "2026-12-14", "high": 70, "low": 50, "label": "Sunny", "code": None},
            ]
            with mock.patch.object(
                forecast, "_fetch_open_meteo", mock.AsyncMock(return_value=[{"date": "x"}])
            ) as om, mock.patch.object(
                forecast, "_fetch_nws", mock.AsyncMock(return_value=nws_days)
            ) as nws:
                payload = asyncio.run(
                    forecast.fetch_forecast(node_info=path, demo=False, provider="nws")
                )
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["source"], "nws")
        self.assertEqual(payload["days"], nws_days)
        nws.assert_awaited_once()
        om.assert_not_awaited()

    def test_provider_open_meteo_does_not_fall_back_to_nws(self):
        import asyncio

        forecast._cache.clear()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "node_info.ini"
            path.write_text(
                "[general]\nWX_CODE = 29.42,-95.26\nWX_LOCATION = Alvin, Texas\nTEMP_UNIT = F\n",
                encoding="utf-8",
            )
            with mock.patch.object(
                forecast, "_fetch_open_meteo", mock.AsyncMock(return_value=None)
            ), mock.patch.object(
                forecast, "_fetch_nws", mock.AsyncMock(return_value=[{"date": "x"}])
            ) as nws:
                payload = asyncio.run(
                    forecast.fetch_forecast(node_info=path, demo=False, provider="open-meteo")
                )
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["source"], "error")
        nws.assert_not_awaited()

    def test_us_zip_uses_nominatim_when_open_meteo_geocode_fails(self):
        import asyncio

        forecast._cache.clear()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "node_info.ini"
            path.write_text(
                "[general]\nWX_CODE = 77511\nWX_LOCATION = Alvin, Texas\nTEMP_UNIT = F\n",
                encoding="utf-8",
            )
            nws_days = [
                {"date": "2026-12-14", "high": 70, "low": 50, "label": "Sunny", "code": None},
            ]
            with mock.patch.object(
                forecast, "_geocode_open_meteo", mock.AsyncMock(return_value=None)
            ), mock.patch.object(
                forecast,
                "_geocode_us_zip",
                mock.AsyncMock(return_value=(29.42, -95.26, "Alvin, Texas")),
            ) as zip_geo, mock.patch.object(
                forecast, "_fetch_nws", mock.AsyncMock(return_value=nws_days)
            ) as nws:
                payload = asyncio.run(
                    forecast.fetch_forecast(node_info=path, demo=False, provider="nws")
                )
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["source"], "nws")
        zip_geo.assert_awaited()
        nws.assert_awaited_once()

    def test_redirect_off_allowlist_is_refused(self):
        import asyncio

        class FakeResponse:
            def __init__(self, status, headers=None, url="https://api.weather.gov/points/1,2"):
                self.status = status
                self.headers = headers or {}
                self.url = mock.Mock(host=urlparse_host(url), __str__=lambda self: url)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def json(self, content_type=None):
                return {"ok": True}

        def urlparse_host(url):
            from urllib.parse import urlparse

            return urlparse(url).hostname

        calls = {"n": 0}

        def fake_get(url, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return FakeResponse(302, {"Location": "https://evil.example/steal"}, url)
            return FakeResponse(200)

        session = mock.Mock()
        session.get = fake_get
        data = asyncio.run(forecast._get_json(session, "https://api.weather.gov/points/1,2"))
        self.assertIsNone(data)
        self.assertEqual(calls["n"], 1)


if __name__ == "__main__":
    unittest.main()
