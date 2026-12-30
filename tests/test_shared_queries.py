"""Consultas concorrentes com relógio e provedores simulados, sem Telegram."""
import asyncio
import unittest
from unittest.mock import AsyncMock, patch

import httpx

import bot


class SharedQueries(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for name in ("geocode_cache", "place_cache", "forecast_cache"):
            patcher = patch.object(bot, name, bot.TTLCache())
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_simultaneous_forecasts_and_refresh(self):
        payload = {"current": {"temperature_2m": 20}, "timezone": "UTC"}
        with patch.object(bot, "_fetch_open_meteo_forecast", return_value=(payload, 200)) as fetch:
            a, b = await asyncio.gather(
                bot.fetch_forecast(1, 2), bot.fetch_forecast(1.000001, 2)
            )
            fetch.assert_awaited_once()
            a["current"]["temperature_2m"] = 0
            self.assertEqual(b["current"]["temperature_2m"], 20)
            self.assertEqual(await bot.fetch_forecast(1, 2), b)
            await asyncio.gather(*(bot.fetch_forecast(1, 2, force=True) for _ in range(4)))
            self.assertEqual(fetch.await_count, 2)
            await bot.fetch_forecast(1, 3)
            self.assertEqual(fetch.await_count, 3)

    async def test_shared_city_also_fills_reverse_cache(self):
        place = {"name": "Porto Alegre", "latitude": 1, "longitude": 2}
        with patch.object(bot, "_geocode_city_uncached", return_value=place) as fetch:
            await asyncio.gather(bot.geocode_city(" Porto  Alegre "), bot.geocode_city("porto alegre"))
            self.assertEqual(await bot.geocode_city("PORTO ALEGRE"), place)
            fetch.assert_awaited_once()
            self.assertEqual(await bot.reverse_geocode(1, 2), place)

    async def test_reverse_shares_result_without_caching_failure(self):
        with patch.object(bot, "_request_json", side_effect=[
            bot.ProviderError("Nominatim", "falha"), ({"address": {"city": "Manaus"}}, 200),
        ]) as request:
            self.assertEqual((await bot.reverse_geocode(1, 2))["name"], "Sua localização")
            results = await asyncio.gather(*(bot.reverse_geocode(1, 2) for _ in range(3)))
            self.assertEqual([r["name"] for r in results], ["Manaus"] * 3)
            self.assertEqual((await bot.reverse_geocode(1, 2))["name"], "Manaus")
            self.assertEqual(request.await_count, 2)

    async def test_cancel_one_waiter_and_retry_after_error(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def lookup(city):
            started.set()
            await release.wait()
            raise bot.CityNotFoundError(city)

        with patch.object(bot, "_geocode_city_uncached", side_effect=lookup) as fetch:
            first = asyncio.create_task(bot.geocode_city("cidade"))
            second = asyncio.create_task(bot.geocode_city("cidade"))
            await started.wait()
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
            release.set()
            with self.assertRaises(bot.CityNotFoundError):
                await second
            with self.assertRaises(bot.CityNotFoundError):
                await bot.geocode_city("cidade")
            self.assertEqual(fetch.await_count, 2)
            self.assertFalse(bot.geocode_cache._pending)

    async def test_cache_expires_at_boundary(self):
        cache = bot.TTLCache(ttl=10)
        with patch.object(bot, "time") as clock:
            clock.monotonic.return_value = 0
            cache.set("key", 1)
            clock.monotonic.return_value = 9
            self.assertEqual(cache.get("key"), 1)
            clock.monotonic.return_value = 10
            self.assertIsNone(cache.get("key"))


class Limits(unittest.IsolatedAsyncioTestCase):
    async def test_shared_limits_and_independent_providers(self):
        self.assertIs(bot._limits[bot.GEOCODING_URL], bot._limits[bot.FORECAST_URL])
        self.assertIs(bot._limits[bot.NOMINATIM_SEARCH_URL], bot._limits[bot.REVERSE_GEOCODE_URL])
        self.assertIsNot(bot._limits[bot.FORECAST_URL], bot._limits[bot.MET_NORWAY_URL])
        gate = bot.ProviderLimit(1.1)
        now = 0.0
        starts = []
        real_sleep = asyncio.sleep

        async def advance(delay):
            nonlocal now
            await real_sleep(0)
            now += delay

        async def get(*args, **kwargs):
            starts.append(now)
            return httpx.Response(200, json={})

        urls = [bot.NOMINATIM_SEARCH_URL, bot.REVERSE_GEOCODE_URL] * 2
        client = AsyncMock()
        client.get.side_effect = get
        with patch.dict(bot._limits, dict.fromkeys(urls, gate)), \
                patch.object(bot, "get_http_client", return_value=client), \
                patch.object(bot, "time") as clock, patch("asyncio.sleep", advance):
            clock.monotonic.side_effect = lambda: now
            await asyncio.gather(*(bot._request_json(url, {}, provider="Nominatim") for url in urls))
        self.assertEqual(len(starts), 4)
        for i, start in enumerate(starts):
            self.assertAlmostEqual(start, i * 1.1)

    async def test_429_blocks_both_endpoints_until_retry_after(self):
        gate = bot.ProviderLimit(1)
        client = AsyncMock()
        client.get.side_effect = [
            httpx.Response(429, headers={"Retry-After": "90"}),
            httpx.Response(200, json={"ok": True}),
        ]
        with patch.dict(bot._limits, {bot.FORECAST_URL: gate, bot.GEOCODING_URL: gate}), \
                patch.object(bot, "get_http_client", return_value=client), patch.object(bot, "time") as clock:
            clock.monotonic.return_value = 100
            with self.assertRaises(bot.ProviderError):
                await bot._request_json(bot.FORECAST_URL, {}, provider="Open-Meteo")
            clock.monotonic.return_value = 189
            with self.assertRaises(bot.ProviderError):
                await bot._request_json(bot.GEOCODING_URL, {}, provider="Open-Meteo")
            client.get.assert_awaited_once()
            clock.monotonic.return_value = 190
            await bot._request_json(bot.GEOCODING_URL, {}, provider="Open-Meteo")
            self.assertEqual(client.get.await_count, 2)

    async def test_rolling_daily_limit(self):
        gate = bot.ProviderLimit(1, daily=1)
        with patch.object(bot, "time") as clock:
            clock.monotonic.return_value = 0
            await gate.acquire("teste")
            clock.monotonic.return_value = 86399
            with self.assertRaises(bot.ProviderError):
                await gate.acquire("teste")
            clock.monotonic.return_value = 86400
            await gate.acquire("teste")
