#!/usr/bin/env python3
"""Testes do bot de clima: persistência, previsão, alertas, menu e webhook."""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import bot  # noqa: E402
import db  # noqa: E402

MANAUS = (-3.1190, -60.0217)
JI_PARANA = (-10.8853, -61.9517)
FAKE_TOKEN = "123456789:AAHxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"


def _run(coro):
    return asyncio.run(coro)


class PersistenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        db.init_db(self.tmp.name)

    def tearDown(self) -> None:
        db.close_db()
        for suffix in ("", "-wal", "-shm"):
            path = self.tmp.name + suffix
            if os.path.exists(path):
                os.unlink(path)

    def test_save_and_load_favorite_city(self) -> None:
        db.save_favorite(
            42,
            42,
            {"name": "Manaus", "admin1": "Amazonas", "country": "Brasil"},
            MANAUS[0],
            MANAUS[1],
            "America/Manaus",
        )
        user = db.get_user(42)
        place = db.favorite_place(user)
        self.assertIsNotNone(place)
        assert place is not None
        self.assertEqual(place["name"], "Manaus")
        self.assertAlmostEqual(place["latitude"], MANAUS[0])
        self.assertEqual(place["timezone"], "America/Manaus")
        self.assertTrue(db.is_favorite_coords(user, MANAUS[0], MANAUS[1]))

    def test_daily_alert_schedule(self) -> None:
        db.ensure_user(7, 7)
        user = db.set_daily_alert(7, 7, enabled=True, time_hhmm="07:30")
        self.assertTrue(user["daily_alert_enabled"])
        self.assertEqual(user["daily_alert_time"], "07:30")
        listed = db.users_with_daily_alerts()
        self.assertEqual(listed, [])  # ainda sem cidade
        db.save_favorite(
            7, 7, {"name": "Ji-Paraná", "admin1": "Rondônia", "country": "Brasil"},
            JI_PARANA[0], JI_PARANA[1], "America/Manaus",
        )
        listed = db.users_with_daily_alerts()
        self.assertEqual(len(listed), 1)
        db.mark_daily_sent(7, "2026-12-24")
        self.assertEqual(db.get_user(7)["last_daily_sent_date"], "2026-12-24")

    def test_change_alert_toggle_and_cooldowns(self) -> None:
        db.save_favorite(
            9, 9, {"name": "Manaus", "admin1": "Amazonas", "country": "Brasil"},
            MANAUS[0], MANAUS[1], "America/Manaus",
        )
        user = db.set_change_alerts(9, 9, True)
        self.assertTrue(user["change_alerts_enabled"])
        self.assertEqual(len(db.users_with_change_alerts()), 1)
        now = datetime(2026, 12, 24, 15, 0, tzinfo=timezone.utc)
        self.assertFalse(db.cooldown_active(9, "rain", hours=3, now=now))
        db.set_cooldown(9, "rain", now)
        self.assertTrue(db.cooldown_active(9, "rain", hours=3, now=now + timedelta(hours=2)))
        self.assertFalse(db.cooldown_active(9, "rain", hours=3, now=now + timedelta(hours=3, minutes=1)))
        db.set_change_alerts(9, 9, False)
        self.assertEqual(db.users_with_change_alerts(), [])

    def test_snapshot_roundtrip(self) -> None:
        db.ensure_user(3, 3)
        db.save_weather_snapshot(
            3,
            {
                "temp": 31.2,
                "feels": 35.0,
                "weather_code": 61,
                "wind": 12.0,
                "precip": 1.4,
                "raining": True,
            },
        )
        snap = db.snapshot_from_user(db.get_user(3))
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertEqual(snap["temp"], 31.2)
        self.assertTrue(snap["raining"])


class DetectorAndSchedulerTests(unittest.TestCase):
    def _forecast(self, **overrides):
        now = datetime.now(ZoneInfo("America/Manaus")).replace(minute=0, second=0, microsecond=0)
        times = [(now + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M") for i in range(6)]
        data = {
            "timezone": "America/Manaus",
            "longitude": MANAUS[1],
            "current": {
                "temperature_2m": 30.0,
                "apparent_temperature": 33.0,
                "weather_code": 1,
                "wind_speed_10m": 10.0,
                "precipitation": 0.0,
            },
            "hourly": {
                "time": times,
                "temperature_2m": [30.0, 30.2, 30.1, 29.8, 29.5, 29.0],
                "apparent_temperature": [33.0, 33.1, 33.0, 32.5, 32.0, 31.8],
                "precipitation_probability": [10, 10, 15, 20, 20, 10],
                "precipitation": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                "weather_code": [1, 1, 2, 2, 2, 1],
                "wind_speed_10m": [10, 11, 12, 10, 9, 8],
            },
        }
        data["current"].update(overrides.get("current", {}))
        if "hourly" in overrides:
            data["hourly"].update(overrides["hourly"])
        return data

    def test_rain_approaching(self) -> None:
        data = self._forecast(
            hourly={
                "precipitation_probability": [10, 40, 80, 85, 70, 40],
                "precipitation": [0.0, 0.2, 1.5, 2.4, 1.0, 0.1],
                "weather_code": [1, 2, 61, 63, 61, 3],
            }
        )
        alerts = bot.detect_weather_changes({"temp": 30.0, "raining": False}, data)
        types = {item["type"] for item in alerts}
        self.assertIn("rain", types)
        self.assertTrue(any("Chuva" in item["title"] for item in alerts))

    def test_storm_approaching(self) -> None:
        data = self._forecast(
            hourly={"weather_code": [2, 2, 95, 95, 61, 3]}
        )
        alerts = bot.detect_weather_changes({"temp": 30.0}, data)
        self.assertTrue(any("Tempestade" in item["title"] for item in alerts))

    def test_sharp_temp_drop_and_spike(self) -> None:
        drop = bot.detect_weather_changes(
            {"temp": 32.0, "raining": False},
            self._forecast(current={"temperature_2m": 26.0, "weather_code": 3, "precipitation": 0.0}),
        )
        self.assertTrue(any(item["type"] == "temp" for item in drop))
        spike_data = self._forecast(
            hourly={"temperature_2m": [24.0, 25.0, 27.0, 30.0, 31.0, 31.5]}
        )
        spike_data["current"]["temperature_2m"] = 24.0
        spike = bot.detect_weather_changes({"temp": 24.0}, spike_data)
        self.assertTrue(any(item["type"] == "temp" for item in spike))

    def test_strong_wind(self) -> None:
        data = self._forecast(current={"wind_speed_10m": 44.0, "weather_code": 2, "precipitation": 0.0})
        alerts = bot.detect_weather_changes({"temp": 30.0}, data)
        self.assertTrue(any(item["type"] == "wind" for item in alerts))

    def test_cooldown_suppression_logic(self) -> None:
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        try:
            db.init_db(tmp.name)
            db.ensure_user(1, 1)
            now = datetime.now(timezone.utc)
            db.set_cooldown(1, "rain", now)
            self.assertTrue(db.cooldown_active(1, "rain", hours=3, now=now + timedelta(minutes=30)))
            self.assertFalse(db.cooldown_active(1, "wind", hours=3, now=now + timedelta(minutes=30)))
        finally:
            db.close_db()
            os.unlink(tmp.name)

    def test_daily_scheduler_timezone(self) -> None:
        tz = ZoneInfo("America/Manaus")
        now = datetime(2026, 12, 24, 7, 5, tzinfo=tz)
        self.assertTrue(bot.should_send_daily_alert(now, "07:00", None))
        self.assertFalse(bot.should_send_daily_alert(now, "07:00", "2026-12-24"))
        later = datetime(2026, 12, 24, 7, 20, tzinfo=tz)
        self.assertFalse(bot.should_send_daily_alert(later, "07:00", None))
        early = datetime(2026, 12, 24, 6, 59, tzinfo=tz)
        self.assertFalse(bot.should_send_daily_alert(early, "07:00", None))
        self.assertEqual(bot.parse_hhmm("7:30"), "07:30")
        self.assertIsNone(bot.parse_hhmm("25:00"))
        self.assertEqual(bot.resolve_timezone_name({"timezone": "America/Manaus"}), "America/Manaus")
        self.assertEqual(bot.resolve_timezone_name({}, None), "America/Manaus")
        self.assertEqual(bot.timezone_from_offset(-4), "America/Manaus")


class MenuAndRuntimeTests(unittest.TestCase):
    def test_callback_data_under_64_bytes(self) -> None:
        values = bot.collect_all_callback_data()
        self.assertTrue(values)
        for value in values:
            self.assertLessEqual(len(value.encode("utf-8")), 64, value)
            self.assertEqual(value, bot.assert_callback_data(value))

    def test_menu_keyboard_layout(self) -> None:
        labels = [
            button.text
            for row in bot.main_menu_keyboard().inline_keyboard
            for button in row
        ]
        self.assertEqual(
            labels,
            [
                "🌤️ Clima agora",
                "🕒 Por horário",
                "📅 Previsão 5 dias",
                "⭐ Minha cidade",
                "🔔 Alertas",
                "❓ Ajuda",
            ],
        )

    def test_weather_card_buttons(self) -> None:
        markup = bot.weather_actions_keyboard(*MANAUS, is_favorite=False)
        labels = [button.text for row in markup.inline_keyboard for button in row]
        self.assertIn("⭐ Salvar favorita", labels)
        saved = bot.weather_actions_keyboard(*MANAUS, is_favorite=True)
        saved_labels = [button.text for row in saved.inline_keyboard for button in row]
        self.assertIn("⭐ Favorita ✓", saved_labels)

    def test_webhook_and_jobqueue_init(self) -> None:
        polling = bot.resolve_run_config({}, token=FAKE_TOKEN)
        self.assertEqual(polling["mode"], "polling")
        webhook = bot.resolve_run_config(
            {
                "WEBHOOK_URL": "https://telegram-weather-bot.onrender.com",
                "PORT": "10000",
            },
            token=FAKE_TOKEN,
        )
        self.assertEqual(webhook["mode"], "webhook")
        self.assertEqual(webhook["listen"], "0.0.0.0")
        self.assertEqual(webhook["port"], 10000)
        self.assertTrue(webhook["webhook_url"].startswith("https://"))
        app = bot.build_application(FAKE_TOKEN)
        self.assertIsNotNone(app.job_queue)
        self.assertTrue(bot.schedule_jobs(app))
        jobs = {job.name for job in app.job_queue.jobs()}
        self.assertIn("daily-alerts", jobs)
        self.assertIn("change-alerts", jobs)
        commands = [cmd.command for cmd in bot.BOT_COMMANDS_PT]
        self.assertEqual(
            commands,
            ["start", "clima", "horaria", "previsao", "cidade", "alertas", "ajuda"],
        )

    def test_hourly_format_from_normalized_payload(self) -> None:
        now = datetime.now(ZoneInfo("America/Manaus")).replace(minute=0, second=0, microsecond=0)
        times = [(now + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M") for i in range(12)]
        data = {
            "timezone": "America/Manaus",
            "provider": "Open-Meteo",
            "hourly": {
                "time": times,
                "temperature_2m": [28 + i * 0.1 for i in range(12)],
                "apparent_temperature": [30 + i * 0.1 for i in range(12)],
                "precipitation_probability": [20] * 12,
                "precipitation": [0.0] * 12,
                "weather_code": [2] * 12,
                "wind_speed_10m": [8] * 12,
            },
        }
        text = bot.format_hourly({"name": "Manaus", "admin1": "Amazonas", "country": "Brasil"}, data)
        self.assertIn("Próximas 12 horas", text)
        self.assertIn("Manaus", text)
        self.assertGreaterEqual(text.count("☔"), 12)


class LiveForecastTests(unittest.TestCase):
    def test_open_meteo_hourly_manaus_and_jiparana(self) -> None:
        async def check() -> None:
            await bot.close_http_client()
            bot.get_http_client()
            try:
                for lat, lon, label in (
                    (*MANAUS, "Manaus"),
                    (*JI_PARANA, "Ji-Paraná"),
                ):
                    data = await bot.fetch_forecast(lat, lon, force=True)
                    self.assertIn(data.get("provider"), {"Open-Meteo", "MET Norway"})
                    hourly = data.get("hourly") or {}
                    self.assertTrue(hourly.get("time"), f"hourly vazio para {label}")
                    text = bot.format_hourly({"name": label}, data)
                    self.assertIn("Próximas 12 horas", text)
                    self.assertIn(label, text)
                    slots = bot.upcoming_hourly_slots(data, hours=12)
                    self.assertGreaterEqual(len(slots), 6, f"poucos horários para {label}")
                    cached = await bot.fetch_forecast(lat, lon)
                    self.assertEqual(cached.get("provider"), data.get("provider"))
                    print(f"\n--- Open-Meteo/fallback {label} ---\n{text}\n")
            finally:
                await bot.close_http_client()

        _run(check())

    def test_forced_met_norway_hourly(self) -> None:
        async def check() -> None:
            await bot.close_http_client()
            bot.get_http_client()
            try:
                for lat, lon, label in (
                    (*MANAUS, "Manaus"),
                    (*JI_PARANA, "Ji-Paraná"),
                ):
                    data, status = await bot._fetch_met_norway_forecast(lat, lon)
                    self.assertEqual(status, 200)
                    self.assertEqual(data.get("provider"), "MET Norway")
                    hourly = data.get("hourly") or {}
                    self.assertTrue(hourly.get("time"), f"MET hourly vazio para {label}")
                    self.assertTrue(hourly.get("temperature_2m"))
                    text = bot.format_hourly({"name": label}, data)
                    self.assertIn("Próximas 12 horas", text)
                    current = bot.format_current({"name": label}, data)
                    self.assertIn("Sensação térmica", current)
                    self.assertIn("Umidade", current)
                    forecast = bot.format_forecast({"name": label}, data)
                    self.assertIn("Previsão de 5 dias", forecast)
                    print(f"\n--- MET Norway {label} ---\n{text}\n")
            finally:
                await bot.close_http_client()

        _run(check())


if __name__ == "__main__":
    unittest.main()
