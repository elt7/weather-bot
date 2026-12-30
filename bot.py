#!/usr/bin/env python3
"""Bot de clima para o Telegram (pt-BR).

Usa a API gratuita Open-Meteo (geocodificação + previsão), sem chave de API.
Se a Open-Meteo falhar (limite, rede, timeout ou payload inválido), o bot
recorre automaticamente ao MET Norway (previsão) e ao Nominatim (cidades).
A única configuração necessária é o TELEGRAM_BOT_TOKEN (token do @BotFather).
"""

from __future__ import annotations

import asyncio
from copy import deepcopy
from email.utils import parsedate_to_datetime
import hashlib
import html
import logging
import math
import os
import re
import sys
import time
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from dotenv import load_dotenv
from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import db

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
MET_NORWAY_URL = "https://api.met.no/weatherapi/locationforecast/2.0/compact"
NOMINATIM_SEARCH_URL = "https://nominatim.openstreetmap.org/search"
REVERSE_GEOCODE_URL = "https://nominatim.openstreetmap.org/reverse"
# MET Norway e Nominatim exigem um User-Agent identificável, com URL de contato.
USER_AGENT = "telegram-weather-bot/1.2 (+https://github.com/elt7/weather-bot)"
HTTP_TIMEOUT = 10.0
REVERSE_GEOCODE_TIMEOUT = 2.5  # Nominatim lento nunca deve atrasar a resposta
CACHE_TTL = 3600.0  # 1 hora
FORECAST_CACHE_TTL = 600.0  # 10 minutos
CACHE_MAXSIZE = 1000
DEFAULT_TIMEZONE = "America/Manaus"
CALLBACK_DATA_LIMIT = 64
ALERT_COOLDOWN_HOURS = 3.0
DAILY_ALERT_WINDOW_MINUTES = 10
CHANGE_ALERT_INTERVAL = 1800  # 30 minutos
DAILY_ALERT_INTERVAL = 60
LOCATION_BUTTON_TEXT = "📍 Enviar minha localização"
TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
DAILY_TIME_CHOICES = ("06:00", "07:00", "08:00", "12:00", "18:00", "20:00")

RAIN_CODES = {51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82, 95, 96, 99}
STORM_CODES = {82, 95, 96, 99}

# Códigos WMO (weather_code) -> (descrição em pt-BR, emoji)
WMO_CODES: dict[int, tuple[str, str]] = {
    0: ("Céu limpo", "☀️"),
    1: ("Predominantemente limpo", "🌤️"),
    2: ("Parcialmente nublado", "⛅"),
    3: ("Nublado", "☁️"),
    45: ("Neblina", "🌫️"),
    48: ("Neblina com geada", "🌫️"),
    51: ("Garoa fraca", "🌦️"),
    53: ("Garoa moderada", "🌦️"),
    55: ("Garoa intensa", "🌧️"),
    56: ("Garoa congelante fraca", "🌧️"),
    57: ("Garoa congelante intensa", "🌧️"),
    61: ("Chuva fraca", "🌧️"),
    63: ("Chuva moderada", "🌧️"),
    65: ("Chuva forte", "🌧️"),
    66: ("Chuva congelante fraca", "🌧️"),
    67: ("Chuva congelante forte", "🌧️"),
    71: ("Neve fraca", "🌨️"),
    73: ("Neve moderada", "🌨️"),
    75: ("Neve forte", "❄️"),
    77: ("Grãos de neve", "🌨️"),
    80: ("Pancadas de chuva fracas", "🌦️"),
    81: ("Pancadas de chuva moderadas", "🌧️"),
    82: ("Pancadas de chuva violentas", "⛈️"),
    85: ("Pancadas de neve fracas", "🌨️"),
    86: ("Pancadas de neve fortes", "❄️"),
    95: ("Trovoada", "⛈️"),
    96: ("Trovoada com granizo fraco", "⛈️"),
    99: ("Trovoada com granizo forte", "⛈️"),
}

# Símbolos MET Norway (sem sufixo _day/_night/_polartwilight) -> código WMO
MET_SYMBOL_TO_WMO: dict[str, int] = {
    "clearsky": 0,
    "fair": 1,
    "partlycloudy": 2,
    "cloudy": 3,
    "fog": 45,
    "lightrain": 61,
    "rain": 63,
    "heavyrain": 65,
    "lightrainshowers": 80,
    "rainshowers": 81,
    "heavyrainshowers": 82,
    "lightrainandthunder": 95,
    "rainandthunder": 95,
    "heavyrainandthunder": 96,
    "lightrainshowersandthunder": 95,
    "rainshowersandthunder": 95,
    "heavyrainshowersandthunder": 99,
    "lightsleet": 56,
    "sleet": 66,
    "heavysleet": 67,
    "lightsleetshowers": 56,
    "sleetshowers": 66,
    "heavysleetshowers": 67,
    "lightsleetandthunder": 95,
    "sleetandthunder": 96,
    "heavysleetandthunder": 99,
    "lightssleetshowersandthunder": 95,
    "sleetshowersandthunder": 96,
    "heavysleetshowersandthunder": 99,
    "lightsnow": 71,
    "snow": 73,
    "heavysnow": 75,
    "lightsnowshowers": 85,
    "snowshowers": 85,
    "heavysnowshowers": 86,
    "lightsnowandthunder": 95,
    "snowandthunder": 95,
    "heavysnowandthunder": 96,
    "lightssnowshowersandthunder": 95,
    "snowshowersandthunder": 95,
    "heavysnowshowersandthunder": 96,
}

WMO_SEVERITY: dict[int, int] = {
    0: 0,
    1: 1,
    2: 2,
    3: 3,
    45: 4,
    48: 5,
    51: 6,
    53: 7,
    55: 8,
    56: 8,
    57: 9,
    61: 10,
    63: 11,
    65: 12,
    66: 11,
    67: 12,
    71: 10,
    73: 11,
    75: 12,
    77: 9,
    80: 10,
    81: 11,
    82: 13,
    85: 10,
    86: 12,
    95: 14,
    96: 15,
    99: 16,
}

WEEKDAYS_PT = [
    "segunda-feira",
    "terça-feira",
    "quarta-feira",
    "quinta-feira",
    "sexta-feira",
    "sábado",
    "domingo",
]

BOT_COMMANDS_PT = [
    BotCommand("start", "Abrir menu principal"),
    BotCommand("clima", "Clima atual de uma cidade (ou favorita)"),
    BotCommand("horaria", "Previsão hora a hora (próximas 12h)"),
    BotCommand("previsao", "Previsão dos próximos 5 dias"),
    BotCommand("cidade", "Definir ou ver sua cidade favorita"),
    BotCommand("alertas", "Configurar alerta diário e alertas de mudança"),
    BotCommand("ajuda", "Ver todos os comandos"),
]

WELCOME_TEXT = (
    "👋 Olá, {name}!\n\n"
    "🌦️ <b>Bot de Clima</b>\n"
    "Tempo agora, hora a hora, 5 dias, cidade favorita e alertas.\n\n"
    "{favorite}"
    "Toque no menu abaixo, digite uma cidade (ex.: <code>Manaus</code>) "
    "ou envie sua localização 📍."
)

HELP_TEXT = (
    "❓ <b>Como usar o bot</b>\n\n"
    "• <code>/start</code> ou <code>/menu</code> — menu principal\n"
    "• <code>/clima</code> ou <code>/clima Manaus</code> — tempo atual\n"
    "• <code>/horaria</code> ou <code>/horaria Manaus</code> — próximas 12 horas\n"
    "• <code>/previsao</code> ou <code>/previsao Manaus</code> — 5 dias\n"
    "• <code>/cidade</code> — ver a cidade favorita\n"
    "• <code>/cidade Manaus</code> — salvar cidade favorita\n"
    "• <code>/alertas</code> — alerta diário e alertas de mudança\n"
    "• <code>/alertas diario 07:30</code> — horário personalizado\n"
    "• Digite o nome de uma cidade a qualquer momento\n"
    "• Use o botão <b>📍 Enviar minha localização</b> para o clima daí\n\n"
    "Se você não informar a cidade, uso a sua <b>favorita</b> ⭐."
)

MSG_CITY_NOT_FOUND = (
    "😕 Não encontrei a cidade <b>{city}</b>.\n"
    "Confira se o nome está escrito corretamente ou tente incluir o estado/país, "
    "por exemplo: <code>Belém, PA</code>."
)
MSG_NO_CITY = (
    "🤔 Qual cidade você quer consultar?\n"
    "Digite o nome, por exemplo <code>Manaus</code>, envie sua localização 📍 "
    "ou salve uma favorita com <code>/cidade Manaus</code>."
)
MSG_NO_FAVORITE = (
    "⭐ Você ainda não tem uma cidade favorita.\n\n"
    "Salve com <code>/cidade Manaus</code>, consulte o clima e toque em "
    "<b>⭐ Salvar favorita</b>, ou envie sua localização 📍."
)
MSG_TIMEOUT = "⏳ O serviço de clima demorou demais para responder. Tente novamente em alguns instantes."
MSG_API_ERROR = "⚠️ Não consegui obter os dados do clima agora. Tente novamente mais tarde."
MSG_BAD_BUTTON = "⚠️ Não consegui ler os dados deste botão. Faça uma nova consulta, por favor."
MSG_NEED_FAVORITE_ALERTS = (
    "🔔 Para ativar alertas, primeiro salve uma cidade favorita.\n"
    "Use <code>/cidade Manaus</code> ou consulte o clima e toque em <b>⭐ Salvar favorita</b>."
)


class WeatherError(Exception):
    """Erro amigável (mensagem em pt-BR) ao consultar o clima."""


class CityNotFoundError(WeatherError):
    pass


class ProviderError(Exception):
    """Falha de um provedor externo (HTTP, rede, timeout ou payload inválido)."""

    def __init__(
        self,
        provider: str,
        detail: str,
        status: int | None = None,
        timeout: bool = False,
    ) -> None:
        super().__init__(detail)
        self.provider = provider
        self.status = status
        self.timeout = timeout


# --------------------------------------------------------------------------- #
# Funções auxiliares de formatação
# --------------------------------------------------------------------------- #
def describe_weather(code: int | None) -> str:
    """Retorna a descrição pt-BR com emoji para um código WMO."""
    if code is None:
        return "Condição desconhecida ❓"
    desc, emoji = WMO_CODES.get(int(code), ("Condição desconhecida", "❓"))
    return f"{desc} {emoji}"


def weather_emoji(code: int | None) -> str:
    if code is None:
        return "❓"
    return WMO_CODES.get(int(code), ("Condição desconhecida", "❓"))[1]


def fmt_temp(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value:.1f}".replace(".", ",") + " °C"


def fmt_number(value: float | None, unit: str, decimals: int = 0) -> str:
    if value is None:
        return "—"
    sep = "" if unit == "%" else " "
    return f"{value:.{decimals}f}".replace(".", ",") + f"{sep}{unit}"


def place_label(place: dict) -> str:
    """Monta 'Cidade, Estado, País' sem partes repetidas ou vazias."""
    parts: list[str] = []
    for key in ("name", "admin1", "country"):
        value = place.get(key)
        if value and value not in parts:
            parts.append(str(value))
    return ", ".join(parts) if parts else "Localização desconhecida"


def format_day(iso_date: str, index: int) -> str:
    d = date.fromisoformat(iso_date)
    if index == 0:
        label = "Hoje"
    elif index == 1:
        label = "Amanhã"
    else:
        label = WEEKDAYS_PT[d.weekday()].capitalize()
    return f"{label}, {d.strftime('%d/%m')}"


def _daily_value(daily: dict, key: str, index: int):
    values = daily.get(key) or []
    return values[index] if index < len(values) else None


def format_rain(daily: dict, index: int, *, forecast: bool = False) -> str:
    """Linha de chuva: probabilidade (Open-Meteo) ou milímetros (MET Norway)."""
    probability = _daily_value(daily, "precipitation_probability_max", index)
    if probability is not None:
        label = "Chance de chuva" if forecast else "Probabilidade de chuva"
        return f"☔ {label}: {fmt_number(probability, '%')}"
    amount = _daily_value(daily, "precipitation_sum", index)
    if amount is None:
        label = "Chance de chuva" if forecast else "Probabilidade de chuva"
        return f"☔ {label}: —"
    if amount < 0.05:
        return "☔ Chuva: sem precipitação prevista"
    return f"☔ Chuva prevista: {fmt_number(amount, 'mm', 1)}"


def format_clock(value: str | None) -> str | None:
    if not value:
        return None
    try:
        if "T" in value:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).strftime("%H:%M")
        return value[-5:] if len(value) >= 5 else value
    except ValueError:
        return None


def heat_index_celsius(temp_c: float, humidity: float) -> float:
    """Índice de calor da NOAA/NWS, em °C (fórmula de Rothfusz)."""
    temp_f = temp_c * 9.0 / 5.0 + 32.0
    rh = humidity
    if temp_f < 80.0:
        simple = 0.5 * (temp_f + 61.0 + (temp_f - 68.0) * 1.2 + rh * 0.094)
        if simple < 80.0:
            return (simple - 32.0) * 5.0 / 9.0
    heat_f = (
        -42.379
        + 2.04901523 * temp_f
        + 10.14333127 * rh
        - 0.22475541 * temp_f * rh
        - 0.00683783 * temp_f * temp_f
        - 0.05481717 * rh * rh
        + 0.00122874 * temp_f * temp_f * rh
        + 0.00085282 * temp_f * rh * rh
        - 0.00000199 * temp_f * temp_f * rh * rh
    )
    if rh < 13.0 and 80.0 <= temp_f <= 112.0:
        heat_f -= ((13.0 - rh) / 4.0) * math.sqrt((17.0 - abs(temp_f - 95.0)) / 17.0)
    elif rh > 85.0 and 80.0 <= temp_f <= 87.0:
        heat_f += ((rh - 85.0) / 10.0) * ((87.0 - temp_f) / 5.0)
    return (heat_f - 32.0) * 5.0 / 9.0


def wind_chill_celsius(temp_c: float, wind_kmh: float) -> float:
    """Sensação térmica por vento (NWS), válida para frio e vento >= 4,8 km/h."""
    return (
        13.12
        + 0.6215 * temp_c
        - 11.37 * (wind_kmh ** 0.16)
        + 0.3965 * temp_c * (wind_kmh ** 0.16)
    )


def steadman_apparent_temperature(temp_c: float, humidity: float, wind_kmh: float) -> float:
    """Temperatura aparente de Steadman (BOM): umidade + vento."""
    vapor = (humidity / 100.0) * 6.105 * math.exp(17.27 * temp_c / (237.7 + temp_c))
    wind_ms = wind_kmh / 3.6
    return temp_c + 0.33 * vapor - 0.70 * wind_ms - 4.00


def apparent_temperature(
    temp_c: float | None,
    humidity: float | None,
    wind_kmh: float | None,
) -> float | None:
    """Sensação térmica: wind chill no frio, índice de calor no calor, Steadman no meio."""
    if temp_c is None:
        return None
    temp = float(temp_c)
    rh = 50.0 if humidity is None else max(0.0, min(100.0, float(humidity)))
    wind = 0.0 if wind_kmh is None else max(0.0, float(wind_kmh))
    if temp <= 10.0 and wind >= 4.8:
        return wind_chill_celsius(temp, wind)
    if temp >= 26.7:
        return heat_index_celsius(temp, rh)
    return steadman_apparent_temperature(temp, rh, wind)


def met_symbol_to_wmo(symbol_code: str | None) -> int | None:
    if not symbol_code:
        return None
    base = symbol_code
    for suffix in ("_day", "_night", "_polartwilight"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
            break
    return MET_SYMBOL_TO_WMO.get(base)


def parse_hhmm(value: str | None) -> str | None:
    if not value:
        return None
    match = TIME_RE.match(value.strip())
    if not match:
        return None
    return f"{int(match.group(1)):02d}:{match.group(2)}"


def zoneinfo_or_default(name: str | None) -> ZoneInfo:
    candidate = (name or DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE
    try:
        return ZoneInfo(candidate)
    except ZoneInfoNotFoundError:
        return ZoneInfo(DEFAULT_TIMEZONE)


def timezone_from_offset(offset_hours: int | None) -> str:
    if offset_hours is None:
        return DEFAULT_TIMEZONE
    if int(offset_hours) == -4:
        return DEFAULT_TIMEZONE
    # Etc/GMT inverte o sinal: UTC-3 => Etc/GMT+3
    inverted = -int(offset_hours)
    sign = "+" if inverted >= 0 else ""
    return f"Etc/GMT{sign}{inverted}"


def resolve_timezone_name(data: dict | None, lon: float | None = None) -> str:
    if data:
        tz = data.get("timezone")
        if isinstance(tz, str) and tz.strip():
            try:
                ZoneInfo(tz.strip())
                return tz.strip()
            except ZoneInfoNotFoundError:
                pass
        offset = data.get("timezone_offset_hours")
        if offset is None and data.get("utc_offset_seconds") is not None:
            try:
                offset = int(round(float(data["utc_offset_seconds"]) / 3600.0))
            except (TypeError, ValueError):
                offset = None
        if offset is not None:
            return timezone_from_offset(int(offset))
    if lon is not None:
        return timezone_from_offset(approx_utc_offset_hours(lon))
    return DEFAULT_TIMEZONE


def forecast_local_now(data: dict) -> datetime:
    tz_name = resolve_timezone_name(data, data.get("longitude"))
    return datetime.now(zoneinfo_or_default(tz_name))


def is_rain_code(code: int | None) -> bool:
    return code is not None and int(code) in RAIN_CODES


def is_storm_code(code: int | None) -> bool:
    return code is not None and int(code) in STORM_CODES


def weather_recommendation(
    *,
    temp: float | None,
    rain_chance: float | None,
    precip: float | None,
    weather_code: int | None,
    wind: float | None,
) -> str:
    raining = is_rain_code(weather_code) or (precip is not None and precip >= 0.2)
    if is_storm_code(weather_code):
        return "Há risco de tempestade. Evite áreas abertas e leve capa ou guarda-chuva. ⛈️"
    if raining or (rain_chance is not None and rain_chance >= 50) or (precip is not None and precip >= 1):
        return "Leve um guarda-chuva: a chance de chuva está alta. ☔"
    if wind is not None and wind >= 40:
        return "Vento forte previsto. Evite guarda-chuva e prenda objetos soltos. 💨"
    if temp is not None and temp >= 32:
        return "Dia quente: hidrate-se e prefira sombra nos horários de pico. 🥵"
    if temp is not None and temp <= 16:
        return "Está fresco: vale levar um casaco. 🧥"
    return "Tempo estável para a maior parte do dia. 🌤️"


# --------------------------------------------------------------------------- #
# Acesso às APIs
# --------------------------------------------------------------------------- #
class TTLCache:
    """Cache em memória simples com validade (TTL) e tamanho máximo (LRU)."""

    def __init__(self, ttl: float = CACHE_TTL, maxsize: int = CACHE_MAXSIZE) -> None:
        self.ttl = ttl
        self.maxsize = maxsize
        self._data: OrderedDict[Any, tuple[float, Any]] = OrderedDict()
        self._pending: dict[Any, asyncio.Task] = {}
        self._waiters: dict[Any, int] = {}
        self.hits = 0
        self.misses = 0

    def get(self, key: Any) -> Any | None:
        item = self._data.get(key)
        if item is None:
            self.misses += 1
            return None
        expires, value = item
        if expires <= time.monotonic():
            del self._data[key]
            self.misses += 1
            return None
        self._data.move_to_end(key)
        self.hits += 1
        return value

    def set(self, key: Any, value: Any) -> None:
        self._data[key] = (time.monotonic() + self.ttl, value)
        self._data.move_to_end(key)
        while len(self._data) > self.maxsize:
            self._data.popitem(last=False)

    async def get_or_load(
        self, key: Any, load: Callable[[], Awaitable[dict]], *, force: bool = False
    ) -> dict:
        """Uma consulta por chave, mesmo com atualizações simultâneas."""
        if not force:
            cached = self.get(key)
            if cached is not None:
                return deepcopy(cached)
        task = self._pending.get(key)
        if task is None:
            task = asyncio.create_task(load())
            self._pending[key] = task
            self._waiters[key] = 0
        self._waiters[key] += 1
        try:
            # Um timeout individual não deve cancelar a busca de outro usuário.
            return deepcopy(await asyncio.shield(task))
        finally:
            self._waiters[key] -= 1
            if not self._waiters[key]:
                del self._waiters[key]
                del self._pending[key]
                if not task.done():
                    task.cancel()

    def __len__(self) -> int:
        return len(self._data)


# nome da cidade (normalizado) -> resultado da geocodificação
geocode_cache = TTLCache()
# (lat, lon) arredondados -> dict do lugar {name, admin1, country}
place_cache = TTLCache()
# (lat, lon) arredondados -> previsão já normalizada (Open-Meteo ou MET Norway)
forecast_cache = TTLCache(ttl=FORECAST_CACHE_TTL)

_http_client: httpx.AsyncClient | None = None


def get_http_client() -> httpx.AsyncClient:
    """Retorna o cliente HTTP compartilhado (conexões TLS reaproveitadas)."""
    global _http_client
    if _http_client is None or _http_client.is_closed:
        _http_client = httpx.AsyncClient(
            timeout=HTTP_TIMEOUT,
            headers={"User-Agent": USER_AGENT},
            limits=httpx.Limits(max_connections=50, max_keepalive_connections=20),
        )
    return _http_client


async def close_http_client() -> None:
    global _http_client
    if _http_client is not None and not _http_client.is_closed:
        await _http_client.aclose()
    _http_client = None


def coord_key(lat: float, lon: float) -> tuple[float, float]:
    """Chave estável para coordenadas (mesma precisão usada no botão)."""
    return (round(float(lat), 4), round(float(lon), 4))


def coords_token(lat: float, lon: float) -> str:
    lat_r, lon_r = coord_key(lat, lon)
    return f"{lat_r:.4f},{lon_r:.4f}"


def parse_coords_token(token: str) -> tuple[float, float]:
    lat_s, lon_s = token.split(",", 1)
    return float(lat_s), float(lon_s)


def remember_place(lat: float, lon: float, place: dict) -> None:
    if place.get("name") and place.get("name") != "Sua localização":
        place_cache.set(coord_key(lat, lon), dict(place))


def _status_label(status: int | None) -> str:
    return str(status) if status is not None else "n/a"


class ProviderLimit:
    """Espaça inícios de requisições por provedor no processo do bot."""

    def __init__(self, interval: float, daily: int | None = None) -> None:
        self.interval = interval
        self.daily = daily
        self.starts: deque[float] = deque()
        self.lock = asyncio.Lock()
        self.next_start = 0.0
        self.blocked_until = 0.0

    async def acquire(self, provider: str) -> None:
        async with self.lock:
            now = time.monotonic()
            if self.next_start > now:
                await asyncio.sleep(self.next_start - now)
                now = time.monotonic()
            if now < self.blocked_until:
                raise ProviderError(provider, "pausa após HTTP 429", status=429)
            if self.daily is not None:
                while self.starts and self.starts[0] <= now - 86400:
                    self.starts.popleft()
                if len(self.starts) >= self.daily:
                    raise ProviderError(provider, "limite diário local", status=429)
                self.starts.append(now)
            self.next_start = now + self.interval

    def pause(self, retry_after: str | None) -> None:
        seconds = 60.0
        if retry_after:
            try:
                seconds = int(retry_after)
            except ValueError:
                try:
                    seconds = parsedate_to_datetime(retry_after).timestamp() - time.time()
                except (ValueError, TypeError, OverflowError):
                    pass
        self.blocked_until = max(self.blocked_until, time.monotonic() + max(self.interval, seconds))


_open_meteo_limit = ProviderLimit(1.0, daily=10_000)
_nominatim_limit = ProviderLimit(1.1)
_limits = {
    GEOCODING_URL: _open_meteo_limit,
    FORECAST_URL: _open_meteo_limit,
    NOMINATIM_SEARCH_URL: _nominatim_limit,
    REVERSE_GEOCODE_URL: _nominatim_limit,
    MET_NORWAY_URL: ProviderLimit(1.0),
}


async def _request_json(
    url: str,
    params: dict,
    *,
    provider: str,
    timeout: float | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[Any, int]:
    """GET JSON. Levanta ProviderError em falha HTTP, rede, timeout ou JSON inválido."""
    client = get_http_client()
    kwargs: dict[str, Any] = {}
    if timeout is not None:
        kwargs["timeout"] = timeout
    if headers:
        kwargs["headers"] = headers
    limit = _limits[url]
    await limit.acquire(provider)
    try:
        response = await client.get(url, params=params, **kwargs)
    except httpx.TimeoutException as exc:
        raise ProviderError(provider, f"timeout: {exc}", timeout=True) from exc
    except httpx.HTTPError as exc:
        raise ProviderError(provider, f"erro de rede: {exc}") from exc

    status = response.status_code
    if status == 429:
        limit.pause(response.headers.get("Retry-After"))
    if status >= 400:
        raise ProviderError(provider, f"HTTP {status}", status=status)
    if status == 203:
        logger.warning("Provedor %s retornou HTTP 203 (produto depreciado).", provider)
    try:
        return response.json(), status
    except ValueError as exc:
        raise ProviderError(provider, f"JSON inválido (HTTP {status})", status=status) from exc


def _open_meteo_forecast_valid(data: Any) -> bool:
    if not isinstance(data, dict) or data.get("error"):
        return False
    current = data.get("current")
    daily = data.get("daily")
    if not isinstance(current, dict) or not isinstance(daily, dict):
        return False
    if current.get("temperature_2m") is None:
        return False
    times = daily.get("time") or []
    return bool(times)


def _met_forecast_valid(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    properties = data.get("properties")
    if not isinstance(properties, dict):
        return False
    timeseries = properties.get("timeseries")
    return isinstance(timeseries, list) and bool(timeseries)


def nominatim_headers() -> dict[str, str]:
    return {"User-Agent": USER_AGENT, "Accept": "application/json"}


def met_norway_headers() -> dict[str, str]:
    return {"User-Agent": USER_AGENT, "Accept": "application/json"}


def place_from_nominatim(item: dict) -> dict | None:
    """Converte um resultado Nominatim no mesmo formato da Open-Meteo."""
    try:
        lat = float(item["lat"])
        lon = float(item["lon"])
    except (KeyError, TypeError, ValueError):
        return None
    address = item.get("address") or {}
    name = (
        address.get("city")
        or address.get("town")
        or address.get("village")
        or address.get("municipality")
        or item.get("name")
        or address.get("county")
    )
    if not name:
        return None
    return {
        "name": name,
        "admin1": address.get("state"),
        "country": address.get("country"),
        "latitude": lat,
        "longitude": lon,
    }


async def _open_meteo_geocode(name: str) -> list:
    data, status = await _request_json(
        GEOCODING_URL,
        {"name": name, "count": 1, "language": "pt", "format": "json"},
        provider="Open-Meteo Geocoding",
    )
    if not isinstance(data, dict):
        raise ProviderError(
            "Open-Meteo Geocoding",
            f"payload inválido (HTTP {status})",
            status=status,
        )
    return data.get("results") or []


async def _nominatim_geocode(city: str) -> dict | None:
    last_error: ProviderError | None = None
    for attempt in range(2):
        try:
            data, status = await _request_json(
                NOMINATIM_SEARCH_URL,
                {
                    "q": city,
                    "format": "jsonv2",
                    "limit": 1,
                    "addressdetails": 1,
                    "accept-language": "pt-BR",
                },
                provider="Nominatim Search",
                headers=nominatim_headers(),
            )
            break
        except ProviderError as exc:
            last_error = exc
            retryable = exc.timeout or (exc.status is not None and exc.status >= 500)
            if attempt == 0 and retryable:
                logger.warning(
                    "Nominatim Search falhou (HTTP %s): %s. Tentando novamente.",
                    _status_label(exc.status),
                    exc,
                )
                continue
            raise
    else:
        raise last_error or ProviderError("Nominatim Search", "falha desconhecida")

    if not isinstance(data, list):
        raise ProviderError(
            "Nominatim Search",
            f"payload inválido (HTTP {status})",
            status=status,
        )
    if not data:
        return None
    place = place_from_nominatim(data[0] if isinstance(data[0], dict) else {})
    if place is None:
        raise ProviderError(
            "Nominatim Search",
            f"resultado incompleto (HTTP {status})",
            status=status,
        )
    return place


async def geocode_city(city: str) -> dict:
    """Busca uma cidade pelo nome. Retorna o primeiro resultado da Open-Meteo."""
    city = city.strip()
    cache_key = " ".join(city.casefold().split())

    async def load() -> dict:
        place = await _geocode_city_uncached(city)
        geocode_cache.set(cache_key, place)
        remember_place(place["latitude"], place["longitude"], place)
        return place

    return await geocode_cache.get_or_load(cache_key, load)


async def _geocode_city_uncached(city: str) -> dict:
    primary_error: ProviderError | None = None
    try:
        results = await _open_meteo_geocode(city)
        # "Belém, PA" pode não ser encontrado; tenta só a parte antes da vírgula.
        if not results and "," in city:
            results = await _open_meteo_geocode(city.split(",")[0].strip())
        if results:
            return results[0]
        # Resultado vazio genuíno: a cidade realmente não foi encontrada.
        raise CityNotFoundError(city)
    except CityNotFoundError:
        raise
    except ProviderError as exc:
        primary_error = exc
        logger.warning(
            "Falha no provedor %s (HTTP %s): %s. Tentando fallback Nominatim Search.",
            exc.provider,
            _status_label(exc.status),
            exc,
        )

    try:
        place = await _nominatim_geocode(city)
        if place is None and "," in city:
            place = await _nominatim_geocode(city.split(",")[0].strip())
    except ProviderError as fallback_exc:
        logger.warning(
            "Falha no fallback Nominatim Search (HTTP %s): %s",
            _status_label(fallback_exc.status),
            fallback_exc,
        )
        if primary_error and primary_error.timeout and fallback_exc.timeout:
            raise WeatherError(MSG_TIMEOUT) from fallback_exc
        raise WeatherError(MSG_API_ERROR) from fallback_exc

    if place is None:
        raise CityNotFoundError(city)
    logger.info(
        "Fallback Nominatim Search OK (HTTP 200) para a cidade %s -> %s",
        city,
        place_label(place),
    )
    return place


async def reverse_geocode(lat: float, lon: float) -> dict:
    """Descobre o nome do lugar a partir das coordenadas (usa cache; opcional)."""
    return await place_cache.get_or_load(
        coord_key(lat, lon), lambda: _reverse_geocode_uncached(lat, lon)
    )


async def _reverse_geocode_uncached(lat: float, lon: float) -> dict:
    fallback = {"name": "Sua localização"}
    try:
        data, _ = await _request_json(
            REVERSE_GEOCODE_URL,
            {
                "lat": lat,
                "lon": lon,
                "format": "jsonv2",
                "zoom": 10,
                "accept-language": "pt-BR",
            },
            provider="Nominatim Reverse",
            headers=nominatim_headers(),
            timeout=REVERSE_GEOCODE_TIMEOUT,
        )
    except ProviderError as exc:
        logger.info(
            "Geocodificação reversa Nominatim indisponível (HTTP %s): %s",
            _status_label(exc.status),
            exc,
        )
        return fallback
    if not isinstance(data, dict) or not isinstance(data.get("address"), dict):
        return fallback
    address = data.get("address") or {}
    name = (
        address.get("city")
        or address.get("town")
        or address.get("village")
        or address.get("municipality")
        or address.get("county")
    )
    if not name:
        return fallback
    place = {"name": name, "admin1": address.get("state"), "country": address.get("country")}
    remember_place(lat, lon, place)
    return place


async def reverse_geocode_bounded(lat: float, lon: float) -> dict:
    """reverse_geocode com limite total de tempo: nunca segura a resposta do clima."""
    try:
        return await asyncio.wait_for(
            reverse_geocode(lat, lon), timeout=REVERSE_GEOCODE_TIMEOUT + 0.5
        )
    except Exception as exc:  # noqa: BLE001 (inclui asyncio.TimeoutError)
        if not isinstance(exc, asyncio.TimeoutError):
            logger.info("Geocodificação reversa falhou: %s", exc)
        return {"name": "Sua localização"}


async def _fetch_open_meteo_forecast(lat: float, lon: float) -> tuple[dict, int]:
    data, status = await _request_json(
        FORECAST_URL,
        {
            "latitude": lat,
            "longitude": lon,
            "current": "temperature_2m,relative_humidity_2m,apparent_temperature,"
            "weather_code,wind_speed_10m,precipitation",
            "hourly": "temperature_2m,apparent_temperature,precipitation_probability,"
            "precipitation,weather_code,wind_speed_10m",
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,"
            "apparent_temperature_max,apparent_temperature_min,precipitation_probability_max,"
            "precipitation_sum,sunrise,sunset,uv_index_max",
            "timezone": "auto",
            "forecast_days": 5,
            "wind_speed_unit": "kmh",
        },
        provider="Open-Meteo",
    )
    if not _open_meteo_forecast_valid(data):
        raise ProviderError(
            "Open-Meteo",
            f"payload inválido (HTTP {status})",
            status=status,
        )
    return data, status


def _parse_utc(timestamp: str) -> datetime:
    return datetime.fromisoformat(timestamp.replace("Z", "+00:00"))


def approx_utc_offset_hours(lon: float) -> int:
    """Fuso aproximado a partir da longitude (UTC-4 para Manaus / Ji-Paraná)."""
    return max(-12, min(14, int(round(float(lon) / 15.0))))


def _step_symbol(step_data: dict) -> str | None:
    for key in ("next_1_hours", "next_6_hours", "next_12_hours"):
        block = step_data.get(key) or {}
        symbol = (block.get("summary") or {}).get("symbol_code")
        if symbol:
            return symbol
    return None


def _step_precip_details(step_data: dict) -> dict:
    next_1 = step_data.get("next_1_hours") or {}
    if next_1:
        return next_1.get("details") or {}
    next_6 = step_data.get("next_6_hours") or {}
    return next_6.get("details") or {}


def _dominant_wmo(codes: list[int]) -> int | None:
    if not codes:
        return None
    counts: dict[int, int] = {}
    for code in codes:
        counts[code] = counts.get(code, 0) + 1
    return max(counts, key=lambda code: (counts[code], WMO_SEVERITY.get(code, 0)))


def normalize_met_forecast(payload: dict, lat: float, lon: float) -> dict:
    """Converte o compact do MET Norway no formato usado por format_current/forecast."""
    timeseries = ((payload.get("properties") or {}).get("timeseries")) or []
    if not timeseries:
        raise ProviderError("MET Norway", "timeseries vazio")

    offset = approx_utc_offset_hours(lon)
    now_utc = datetime.now(timezone.utc)

    current_step = timeseries[0]
    for step in timeseries:
        try:
            step_time = _parse_utc(step["time"])
        except (KeyError, TypeError, ValueError):
            continue
        if step_time <= now_utc:
            current_step = step
        else:
            break

    instant = ((current_step.get("data") or {}).get("instant") or {}).get("details") or {}
    temp = instant.get("air_temperature")
    humidity = instant.get("relative_humidity")
    wind_ms = instant.get("wind_speed")
    wind_kmh = None if wind_ms is None else float(wind_ms) * 3.6
    precip_now = _step_precip_details(current_step.get("data") or {}).get("precipitation_amount")
    current = {
        "temperature_2m": temp,
        "relative_humidity_2m": humidity,
        "apparent_temperature": apparent_temperature(temp, humidity, wind_kmh),
        "weather_code": met_symbol_to_wmo(_step_symbol(current_step.get("data") or {})),
        "wind_speed_10m": wind_kmh,
        "precipitation": None if precip_now is None else float(precip_now),
    }

    days: OrderedDict[str, dict[str, Any]] = OrderedDict()
    hourly = {
        "time": [],
        "temperature_2m": [],
        "apparent_temperature": [],
        "precipitation_probability": [],
        "precipitation": [],
        "weather_code": [],
        "wind_speed_10m": [],
    }
    local_now = now_utc + timedelta(hours=offset)
    hourly_cutoff = local_now - timedelta(minutes=45)

    for step in timeseries:
        try:
            local_dt = _parse_utc(step["time"]) + timedelta(hours=offset)
        except (KeyError, TypeError, ValueError):
            continue
        iso_date = local_dt.date().isoformat()
        bucket = days.setdefault(
            iso_date,
            {
                "temps": [],
                "feels": [],
                "day_codes": [],
                "all_codes": [],
                "precip": 0.0,
                "saw_precip": False,
                "max_prob": None,
            },
        )
        details = ((step.get("data") or {}).get("instant") or {}).get("details") or {}
        step_temp = details.get("air_temperature")
        step_humidity = details.get("relative_humidity")
        step_wind_ms = details.get("wind_speed")
        step_wind_kmh = None if step_wind_ms is None else float(step_wind_ms) * 3.6
        feels = None
        if step_temp is not None:
            bucket["temps"].append(float(step_temp))
            feels = apparent_temperature(step_temp, step_humidity, step_wind_kmh)
            if feels is not None:
                bucket["feels"].append(feels)
        wmo = met_symbol_to_wmo(_step_symbol(step.get("data") or {}))
        if wmo is not None:
            bucket["all_codes"].append(wmo)
            if 6 <= local_dt.hour < 18:
                bucket["day_codes"].append(wmo)
        precip_details = _step_precip_details(step.get("data") or {})
        amount = precip_details.get("precipitation_amount")
        if amount is not None:
            bucket["precip"] += float(amount)
            bucket["saw_precip"] = True
        prob = precip_details.get("probability_of_precipitation")
        if prob is not None:
            current_max = bucket["max_prob"]
            bucket["max_prob"] = float(prob) if current_max is None else max(current_max, float(prob))

        if local_dt >= hourly_cutoff and len(hourly["time"]) < 24:
            hourly["time"].append(local_dt.strftime("%Y-%m-%dT%H:%M"))
            hourly["temperature_2m"].append(None if step_temp is None else float(step_temp))
            hourly["apparent_temperature"].append(feels)
            hourly["precipitation_probability"].append(None if prob is None else float(prob))
            hourly["precipitation"].append(None if amount is None else float(amount))
            hourly["weather_code"].append(wmo)
            hourly["wind_speed_10m"].append(step_wind_kmh)

    local_today = (now_utc + timedelta(hours=offset)).date().isoformat()
    selected_dates = [iso for iso in days if iso >= local_today][:5]
    if not selected_dates:
        selected_dates = list(days.keys())[:5]

    daily = {
        "time": [],
        "weather_code": [],
        "temperature_2m_max": [],
        "temperature_2m_min": [],
        "apparent_temperature_max": [],
        "apparent_temperature_min": [],
        "precipitation_probability_max": [],
        "precipitation_sum": [],
    }
    for iso_date in selected_dates:
        bucket = days[iso_date]
        codes = bucket["day_codes"] or bucket["all_codes"]
        daily["time"].append(iso_date)
        daily["weather_code"].append(_dominant_wmo(codes))
        daily["temperature_2m_max"].append(max(bucket["temps"]) if bucket["temps"] else None)
        daily["temperature_2m_min"].append(min(bucket["temps"]) if bucket["temps"] else None)
        daily["apparent_temperature_max"].append(max(bucket["feels"]) if bucket["feels"] else None)
        daily["apparent_temperature_min"].append(min(bucket["feels"]) if bucket["feels"] else None)
        daily["precipitation_probability_max"].append(bucket["max_prob"])
        daily["precipitation_sum"].append(bucket["precip"] if bucket["saw_precip"] else None)

    if current["temperature_2m"] is None or not daily["time"]:
        raise ProviderError("MET Norway", "não foi possível normalizar a previsão")

    return {
        "latitude": lat,
        "longitude": lon,
        "timezone": timezone_from_offset(offset),
        "timezone_offset_hours": offset,
        "current": current,
        "daily": daily,
        "hourly": hourly,
        "provider": "MET Norway",
    }


async def _fetch_met_norway_forecast(lat: float, lon: float) -> tuple[dict, int]:
    lat_r, lon_r = coord_key(lat, lon)
    data, status = await _request_json(
        MET_NORWAY_URL,
        {"lat": lat_r, "lon": lon_r},
        provider="MET Norway",
        headers=met_norway_headers(),
    )
    if not _met_forecast_valid(data):
        raise ProviderError(
            "MET Norway",
            f"payload inválido (HTTP {status})",
            status=status,
        )
    return normalize_met_forecast(data, lat_r, lon_r), status


async def fetch_forecast(lat: float, lon: float, *, force: bool = False) -> dict:
    """Busca tempo atual + previsão diária de 5 dias, com cache e fallback."""
    key = coord_key(lat, lon)
    return await forecast_cache.get_or_load(
        key, lambda: _forecast_uncached(lat, lon), force=force
    )


async def _forecast_uncached(lat: float, lon: float) -> dict:
    key = coord_key(lat, lon)
    primary_error: ProviderError | None = None
    try:
        data, status = await _fetch_open_meteo_forecast(lat, lon)
        data = dict(data)
        data["provider"] = "Open-Meteo"
        if not data.get("timezone"):
            data["timezone"] = resolve_timezone_name(data, lon)
        forecast_cache.set(key, data)
        logger.info(
            "Previsão Open-Meteo OK (HTTP %s) para (%.4f, %.4f).",
            status,
            key[0],
            key[1],
        )
        return data
    except ProviderError as exc:
        primary_error = exc
        logger.warning(
            "Falha no provedor Open-Meteo (HTTP %s): %s. Tentando fallback MET Norway.",
            _status_label(exc.status),
            exc,
        )

    try:
        data, status = await _fetch_met_norway_forecast(lat, lon)
        forecast_cache.set(key, data)
        logger.info(
            "Fallback MET Norway OK (HTTP %s) para (%.4f, %.4f).",
            status,
            key[0],
            key[1],
        )
        return data
    except ProviderError as fallback_exc:
        logger.warning(
            "Falha no fallback MET Norway (HTTP %s): %s",
            _status_label(fallback_exc.status),
            fallback_exc,
        )
        if primary_error and primary_error.timeout and fallback_exc.timeout:
            raise WeatherError(MSG_TIMEOUT) from fallback_exc
        raise WeatherError(MSG_API_ERROR) from fallback_exc


# --------------------------------------------------------------------------- #
# Formatação das respostas
# --------------------------------------------------------------------------- #
def _hourly_index_now(data: dict) -> int:
    hourly = data.get("hourly") or {}
    times = hourly.get("time") or []
    if not times:
        return 0
    now = forecast_local_now(data).replace(tzinfo=None)
    best = 0
    for i, stamp in enumerate(times):
        try:
            dt = datetime.fromisoformat(str(stamp).replace("Z", ""))
        except ValueError:
            continue
        if dt <= now:
            best = i
        else:
            break
    return best


def upcoming_hourly_slots(data: dict, hours: int = 12) -> list[dict[str, Any]]:
    hourly = data.get("hourly") or {}
    times = hourly.get("time") or []
    start = _hourly_index_now(data)
    slots: list[dict[str, Any]] = []
    for i in range(start, min(len(times), start + hours + 1)):
        def val(key: str, _i: int = i):
            values = hourly.get(key) or []
            return values[_i] if _i < len(values) else None

        stamp = times[i]
        try:
            dt = datetime.fromisoformat(str(stamp).replace("Z", ""))
            label = dt.strftime("%H:%M")
        except ValueError:
            label = str(stamp)[-5:]
        slots.append(
            {
                "label": label,
                "temperature": val("temperature_2m"),
                "feels": val("apparent_temperature"),
                "probability": val("precipitation_probability"),
                "precipitation": val("precipitation"),
                "weather_code": val("weather_code"),
                "wind": val("wind_speed_10m"),
            }
        )
        if len(slots) >= hours:
            break
    return slots


def format_hour_rain(slot: dict[str, Any]) -> str:
    probability = slot.get("probability")
    amount = slot.get("precipitation")
    if probability is not None:
        extra = ""
        if amount is not None and float(amount) >= 0.05:
            extra = f" · {fmt_number(amount, 'mm', 1)}"
        return f"☔ {fmt_number(probability, '%')}{extra}"
    if amount is None:
        return "☔ —"
    if float(amount) < 0.05:
        return "☔ 0 mm"
    return f"☔ {fmt_number(amount, 'mm', 1)}"


def format_current(place: dict, data: dict) -> str:
    current = data.get("current") or {}
    daily = data.get("daily") or {}

    def today(key: str):
        values = daily.get(key) or []
        return values[0] if values else None

    rain_chance = today("precipitation_probability_max")
    precip_now = current.get("precipitation")
    sunrise = format_clock(today("sunrise"))
    sunset = format_clock(today("sunset"))
    uv = today("uv_index_max")

    lines = [
        f"📍 <b>{html.escape(place_label(place))}</b>",
        "",
        f"<b>{describe_weather(current.get('weather_code'))}</b>",
        "",
        f"🌡️ Temperatura: <b>{fmt_temp(current.get('temperature_2m'))}</b>",
        f"🥵 Sensação térmica: <b>{fmt_temp(current.get('apparent_temperature'))}</b>",
        f"💧 Umidade: {fmt_number(current.get('relative_humidity_2m'), '%')}",
        f"💨 Vento: {fmt_number(current.get('wind_speed_10m'), 'km/h', 1)}",
        format_rain(daily, 0),
    ]
    if precip_now is not None:
        lines.append(f"🌧️ Precipitação agora: {fmt_number(precip_now, 'mm', 1)}")
    lines += [
        "",
        f"📅 <b>Hoje:</b> mín. {fmt_temp(today('temperature_2m_min'))} / "
        f"máx. {fmt_temp(today('temperature_2m_max'))}",
    ]
    extras = []
    if sunrise:
        extras.append(f"🌅 Nascer do sol: {sunrise}")
    if sunset:
        extras.append(f"🌇 Pôr do sol: {sunset}")
    if uv is not None:
        extras.append(f"🔆 UV máx.: {fmt_number(uv, '', 1).strip()}")
    if extras:
        lines.append("")
        lines.extend(extras)
    lines += [
        "",
        weather_recommendation(
            temp=current.get("temperature_2m"),
            rain_chance=rain_chance,
            precip=precip_now if precip_now is not None else today("precipitation_sum"),
            weather_code=current.get("weather_code"),
            wind=current.get("wind_speed_10m"),
        ),
    ]
    provider = data.get("provider")
    if provider:
        lines += ["", f"<i>Fonte: {html.escape(str(provider))}</i>"]
    return "\n".join(lines)


def format_forecast(place: dict, data: dict) -> str:
    daily = data.get("daily") or {}
    dates = daily.get("time") or []
    lines = [f"📅 <b>Previsão de 5 dias — {html.escape(place_label(place))}</b>"]
    for i, iso_date in enumerate(dates[:5]):
        def val(key: str, _i: int = i):
            values = daily.get(key) or []
            return values[_i] if _i < len(values) else None

        lines += [
            "",
            f"<b>{format_day(iso_date, i)}</b> — {describe_weather(val('weather_code'))}",
            f"🌡️ Mín. {fmt_temp(val('temperature_2m_min'))} / Máx. {fmt_temp(val('temperature_2m_max'))}",
            f"🥵 Sensação: mín. {fmt_temp(val('apparent_temperature_min'))} / "
            f"máx. {fmt_temp(val('apparent_temperature_max'))}",
            format_rain(daily, i, forecast=True),
        ]
        uv = val("uv_index_max")
        if uv is not None:
            lines.append(f"🔆 UV máx.: {fmt_number(uv, '', 1).strip()}")
    provider = data.get("provider")
    if provider:
        lines += ["", f"<i>Fonte: {html.escape(str(provider))}</i>"]
    return "\n".join(lines)


def format_hourly(place: dict, data: dict, hours: int = 12) -> str:
    slots = upcoming_hourly_slots(data, hours=hours)
    lines = [
        f"🕒 <b>Próximas {hours} horas — {html.escape(place_label(place))}</b>",
        "",
    ]
    if not slots:
        lines.append("Não há previsão hora a hora disponível agora.")
        return "\n".join(lines)
    for slot in slots:
        lines.append(
            f"<b>{slot['label']}</b>  {weather_emoji(slot.get('weather_code'))}  "
            f"{fmt_temp(slot.get('temperature'))}  ·  sens. {fmt_temp(slot.get('feels'))}  ·  "
            f"{format_hour_rain(slot)}"
        )
    provider = data.get("provider")
    if provider:
        lines += ["", f"<i>Fonte: {html.escape(str(provider))}</i>"]
    return "\n".join(lines)


def format_daily_alert(place: dict, data: dict) -> str:
    current = data.get("current") or {}
    daily = data.get("daily") or {}

    def today(key: str):
        values = daily.get(key) or []
        return values[0] if values else None

    rec = weather_recommendation(
        temp=current.get("temperature_2m"),
        rain_chance=today("precipitation_probability_max"),
        precip=today("precipitation_sum"),
        weather_code=current.get("weather_code") or today("weather_code"),
        wind=current.get("wind_speed_10m"),
    )
    lines = [
        f"⏰ <b>Alerta diário — {html.escape(place_label(place))}</b>",
        "",
        f"{weather_emoji(current.get('weather_code'))} {describe_weather(current.get('weather_code'))}",
        f"🌡️ Agora: <b>{fmt_temp(current.get('temperature_2m'))}</b> "
        f"(sensação {fmt_temp(current.get('apparent_temperature'))})",
        f"📅 Hoje: mín. {fmt_temp(today('temperature_2m_min'))} / "
        f"máx. {fmt_temp(today('temperature_2m_max'))}",
        format_rain(daily, 0),
        "",
        rec,
    ]
    return "\n".join(lines)


def current_snapshot(data: dict) -> dict[str, Any]:
    current = data.get("current") or {}
    precip = current.get("precipitation")
    code = current.get("weather_code")
    raining = is_rain_code(code) or (precip is not None and float(precip) >= 0.2)
    return {
        "temp": current.get("temperature_2m"),
        "feels": current.get("apparent_temperature"),
        "weather_code": code,
        "wind": current.get("wind_speed_10m"),
        "precip": precip,
        "raining": raining,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


def detect_weather_changes(
    previous: dict[str, Any] | None,
    data: dict,
    *,
    hours_ahead: int = 3,
) -> list[dict[str, str]]:
    """Detecta chuva/tempestade, virada de temperatura e vento forte."""
    current = current_snapshot(data)
    slots = upcoming_hourly_slots(data, hours=hours_ahead + 1)
    future = slots[1 : hours_ahead + 1] if len(slots) > 1 else slots[:hours_ahead]
    alerts: list[dict[str, str]] = []

    currently_raining = bool(current.get("raining"))
    currently_storm = is_storm_code(current.get("weather_code"))
    upcoming_storm = any(is_storm_code(slot.get("weather_code")) for slot in future)
    upcoming_rain = any(
        is_rain_code(slot.get("weather_code"))
        or (slot.get("precipitation") is not None and float(slot["precipitation"]) >= 0.2)
        for slot in future
    )
    high_prob = any(
        slot.get("probability") is not None and float(slot["probability"]) >= 70 for slot in future
    )
    high_precip = any(
        slot.get("precipitation") is not None and float(slot["precipitation"]) >= 2 for slot in future
    )
    precip_sum = 0.0
    saw_precip = False
    for slot in future:
        if slot.get("precipitation") is not None:
            precip_sum += float(slot["precipitation"])
            saw_precip = True
    if saw_precip and precip_sum >= 2:
        high_precip = True

    if upcoming_storm and not currently_storm:
        alerts.append(
            {
                "type": "rain",
                "title": "⛈️ Tempestade se aproximando",
                "body": "Há sinal de tempestade nas próximas 1–3 horas. Vale se proteger e evitar áreas abertas.",
            }
        )
    elif (not currently_raining) and (upcoming_rain or high_prob or high_precip):
        reason = []
        if high_prob:
            reason.append("chance de chuva ≥ 70%")
        if high_precip:
            reason.append("precipitação ≥ 2 mm")
        if upcoming_rain and not reason:
            reason.append("chuva prevista nas próximas horas")
        detail = ", ".join(reason) if reason else "mudança nas próximas horas"
        alerts.append(
            {
                "type": "rain",
                "title": "🌧️ Chuva se aproximando",
                "body": f"A previsão indica chuva em breve ({detail}). Leve um guarda-chuva.",
            }
        )

    temp_now = current.get("temp")
    temp_alert = False
    temp_body = ""
    if (
        previous
        and previous.get("temp") is not None
        and temp_now is not None
        and abs(float(temp_now) - float(previous["temp"])) >= 5
    ):
        delta = float(temp_now) - float(previous["temp"])
        direction = "subiu" if delta > 0 else "caiu"
        temp_alert = True
        temp_body = (
            f"A temperatura {direction} {fmt_temp(abs(delta))} desde a última checagem "
            f"(agora {fmt_temp(temp_now)})."
        )
    elif temp_now is not None and future:
        future_temps = [slot.get("temperature") for slot in future if slot.get("temperature") is not None]
        if future_temps:
            target = future_temps[-1]
            if abs(float(target) - float(temp_now)) >= 5:
                delta = float(target) - float(temp_now)
                direction = "subir" if delta > 0 else "cair"
                temp_alert = True
                temp_body = (
                    f"A temperatura deve {direction} cerca de {fmt_temp(abs(delta))} "
                    f"nas próximas 3 horas (agora {fmt_temp(temp_now)})."
                )
    if temp_alert:
        alerts.append(
            {
                "type": "temp",
                "title": "🌡️ Virada brusca de temperatura",
                "body": temp_body,
            }
        )

    wind_now = current.get("wind")
    strong_now = wind_now is not None and float(wind_now) >= 40
    strong_soon = any(slot.get("wind") is not None and float(slot["wind"]) >= 40 for slot in future)
    if strong_now or strong_soon:
        peak = float(wind_now) if wind_now is not None else 0.0
        for slot in future:
            if slot.get("wind") is not None:
                peak = max(peak, float(slot["wind"]))
        alerts.append(
            {
                "type": "wind",
                "title": "💨 Vento forte",
                "body": f"Rajadas/vento em torno de {fmt_number(peak, 'km/h', 1)}. Redobre a atenção.",
            }
        )
    return alerts


def should_send_daily_alert(
    now_local: datetime,
    alert_time: str,
    last_sent_date: str | None,
    *,
    window_minutes: int = DAILY_ALERT_WINDOW_MINUTES,
) -> bool:
    parsed = parse_hhmm(alert_time)
    if not parsed:
        return False
    if last_sent_date == now_local.date().isoformat():
        return False
    hour, minute = (int(part) for part in parsed.split(":"))
    scheduled = now_local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    delta = (now_local - scheduled).total_seconds()
    return 0 <= delta < window_minutes * 60


def format_change_alert(place: dict, alert: dict[str, str]) -> str:
    return (
        f"{alert['title']}\n"
        f"📍 <b>{html.escape(place_label(place))}</b>\n\n"
        f"{html.escape(alert['body'])}"
    )


# --------------------------------------------------------------------------- #
# Teclados
# --------------------------------------------------------------------------- #
def assert_callback_data(data: str) -> str:
    encoded = data.encode("utf-8")
    if len(encoded) > CALLBACK_DATA_LIMIT:
        raise ValueError(f"callback_data excede {CALLBACK_DATA_LIMIT} bytes: {data!r}")
    return data


def location_reply_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [[KeyboardButton(LOCATION_BUTTON_TEXT, request_location=True)]],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Digite uma cidade ou use o menu",
    )


def main_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🌤️ Clima agora", callback_data=assert_callback_data("m:now")),
                InlineKeyboardButton("🕒 Por horário", callback_data=assert_callback_data("m:hr")),
            ],
            [
                InlineKeyboardButton("📅 Previsão 5 dias", callback_data=assert_callback_data("m:5d")),
                InlineKeyboardButton("⭐ Minha cidade", callback_data=assert_callback_data("m:fav")),
            ],
            [
                InlineKeyboardButton("🔔 Alertas", callback_data=assert_callback_data("m:al")),
                InlineKeyboardButton("❓ Ajuda", callback_data=assert_callback_data("m:help")),
            ],
        ]
    )


def weather_actions_keyboard(lat: float, lon: float, *, is_favorite: bool) -> InlineKeyboardMarkup:
    token = coords_token(lat, lon)
    fav_label = "⭐ Favorita ✓" if is_favorite else "⭐ Salvar favorita"
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🕒 Por horário", callback_data=assert_callback_data(f"h:{token}")),
                InlineKeyboardButton("📅 5 dias", callback_data=assert_callback_data(f"d:{token}")),
            ],
            [
                InlineKeyboardButton("🔄 Atualizar", callback_data=assert_callback_data(f"r:{token}")),
                InlineKeyboardButton(fav_label, callback_data=assert_callback_data(f"f:{token}")),
            ],
            [
                InlineKeyboardButton("🔔 Alertas", callback_data=assert_callback_data("m:al")),
                InlineKeyboardButton("🏠 Menu", callback_data=assert_callback_data("m:home")),
            ],
        ]
    )


def forecast_nav_keyboard(lat: float, lon: float) -> InlineKeyboardMarkup:
    token = coords_token(lat, lon)
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🌤️ Clima agora", callback_data=assert_callback_data(f"n:{token}")),
                InlineKeyboardButton("🕒 Por horário", callback_data=assert_callback_data(f"h:{token}")),
            ],
            [
                InlineKeyboardButton("🏠 Menu", callback_data=assert_callback_data("m:home")),
            ],
        ]
    )


def alerts_keyboard(user: dict[str, Any] | None) -> InlineKeyboardMarkup:
    daily_on = bool(user and user.get("daily_alert_enabled"))
    change_on = bool(user and user.get("change_alerts_enabled"))
    rows = [
        [
            InlineKeyboardButton(
                "⏰ Diário: ON" if daily_on else "⏰ Ativar diário",
                callback_data=assert_callback_data("al:d0" if daily_on else "al:d1"),
            ),
            InlineKeyboardButton(
                "⚡ Mudança: ON" if change_on else "⚡ Ativar mudança",
                callback_data=assert_callback_data("al:c0" if change_on else "al:c1"),
            ),
        ],
        [
            InlineKeyboardButton(label, callback_data=assert_callback_data(f"al:t{label.replace(':', '')}"))
            for label in DAILY_TIME_CHOICES[:3]
        ],
        [
            InlineKeyboardButton(label, callback_data=assert_callback_data(f"al:t{label.replace(':', '')}"))
            for label in DAILY_TIME_CHOICES[3:]
        ],
        [
            InlineKeyboardButton("🔔 Testar alerta", callback_data=assert_callback_data("al:test")),
            InlineKeyboardButton("🏠 Menu", callback_data=assert_callback_data("m:home")),
        ],
    ]
    return InlineKeyboardMarkup(rows)


def collect_all_callback_data() -> list[str]:
    """Lista callback_data gerados pelos teclados (para testes do limite de 64 bytes)."""
    samples = [
        main_menu_keyboard(),
        weather_actions_keyboard(-3.1019, -60.025, is_favorite=False),
        weather_actions_keyboard(-90.0, -180.0, is_favorite=True),
        forecast_nav_keyboard(12.3456, -123.4567),
        alerts_keyboard({"daily_alert_enabled": True, "change_alerts_enabled": False}),
        alerts_keyboard({"daily_alert_enabled": False, "change_alerts_enabled": True}),
    ]
    values: list[str] = []
    for markup in samples:
        for row in markup.inline_keyboard:
            for button in row:
                if button.callback_data:
                    values.append(button.callback_data)
    return values


def favorite_line(user: dict[str, Any] | None) -> str:
    place = db.favorite_place(user)
    if not place:
        return "⭐ Nenhuma cidade favorita ainda.\n\n"
    return f"⭐ Favorita: <b>{html.escape(place_label(place))}</b>\n\n"


def alerts_status_text(user: dict[str, Any] | None) -> str:
    place = db.favorite_place(user)
    city = html.escape(place_label(place)) if place else "não definida"
    tz = (user or {}).get("timezone") or DEFAULT_TIMEZONE
    daily_on = bool(user and user.get("daily_alert_enabled"))
    daily_time = (user or {}).get("daily_alert_time") or db.DEFAULT_DAILY_TIME
    change_on = bool(user and user.get("change_alerts_enabled"))
    return (
        "🔔 <b>Alertas</b>\n\n"
        f"⭐ Cidade: <b>{city}</b>\n"
        f"🕒 Fuso: <code>{html.escape(str(tz))}</code>\n"
        f"⏰ Alerta diário: <b>{'ligado' if daily_on else 'desligado'}</b>"
        f" às <b>{html.escape(str(daily_time))}</b>\n"
        f"⚡ Alertas de mudança: <b>{'ligados' if change_on else 'desligados'}</b>\n\n"
        "O alerta diário envia o resumo do dia no horário local da cidade.\n"
        "Os alertas de mudança avisam chuva/tempestade, virada de temperatura (≥ 5 °C) "
        "e vento forte (≥ 40 km/h), no máximo a cada 3 horas por tipo.\n\n"
        "Horário personalizado: <code>/alertas diario 07:30</code>"
    )


# --------------------------------------------------------------------------- #
# Handlers do Telegram
# --------------------------------------------------------------------------- #
def _user_ids(update: Update) -> tuple[int, int] | None:
    user = update.effective_user
    chat = update.effective_chat
    if user is None or chat is None:
        return None
    return user.id, chat.id


def remember_interaction(update: Update) -> dict[str, Any] | None:
    ids = _user_ids(update)
    if ids is None:
        return None
    return db.ensure_user(ids[0], ids[1])


async def _reply_error(update: Update, exc: WeatherError) -> None:
    if isinstance(exc, CityNotFoundError):
        text = MSG_CITY_NOT_FOUND.format(city=html.escape(str(exc)))
    else:
        text = str(exc)
    message = update.effective_message
    if message:
        await message.reply_text(text, parse_mode=ParseMode.HTML)


async def resolve_place_from_coords(lat: float, lon: float) -> dict:
    cached_place = place_cache.get(coord_key(lat, lon))
    if cached_place is not None:
        return dict(cached_place)
    place = await reverse_geocode_bounded(lat, lon)
    if place.get("name") == "Sua localização":
        place = {"name": f"Coordenadas {lat:.2f}, {lon:.2f}".replace(".", ",")}
    return place


async def load_place_and_forecast(
    lat: float, lon: float, *, force: bool = False
) -> tuple[dict, dict]:
    forecast_result, place_result = await asyncio.gather(
        fetch_forecast(lat, lon, force=force),
        resolve_place_from_coords(lat, lon),
        return_exceptions=True,
    )
    if isinstance(forecast_result, WeatherError):
        raise forecast_result
    if isinstance(forecast_result, BaseException):
        raise forecast_result
    place = place_result if isinstance(place_result, dict) else {"name": "Sua localização"}
    return place, forecast_result


def store_view(update: Update, place: dict, lat: float, lon: float, data: dict) -> None:
    ids = _user_ids(update)
    if ids is None:
        return
    tz = resolve_timezone_name(data, lon)
    db.save_last_view(ids[0], ids[1], place, lat, lon, tz)
    remember_place(lat, lon, place)


async def send_weather_card(
    update: Update,
    place: dict,
    data: dict,
    lat: float,
    lon: float,
    *,
    edit: bool = False,
) -> None:
    user = remember_interaction(update)
    store_view(update, place, lat, lon, data)
    markup = weather_actions_keyboard(
        lat, lon, is_favorite=db.is_favorite_coords(user, lat, lon)
    )
    text = format_current(place, data)
    query = update.callback_query
    if edit and query and query.message:
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        return
    message = update.effective_message
    if message:
        await message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)


async def send_current_for_city(update: Update, city: str) -> None:
    try:
        place = await geocode_city(city)
        data = await fetch_forecast(place["latitude"], place["longitude"])
    except WeatherError as exc:
        await _reply_error(update, exc)
        return
    await send_weather_card(update, place, data, place["latitude"], place["longitude"])


async def send_hourly_for_city(update: Update, city: str) -> None:
    try:
        place = await geocode_city(city)
        data = await fetch_forecast(place["latitude"], place["longitude"])
    except WeatherError as exc:
        await _reply_error(update, exc)
        return
    store_view(update, place, place["latitude"], place["longitude"], data)
    await update.effective_message.reply_text(
        format_hourly(place, data),
        parse_mode=ParseMode.HTML,
        reply_markup=forecast_nav_keyboard(place["latitude"], place["longitude"]),
    )


async def send_forecast_for_city(update: Update, city: str) -> None:
    try:
        place = await geocode_city(city)
        data = await fetch_forecast(place["latitude"], place["longitude"])
    except WeatherError as exc:
        await _reply_error(update, exc)
        return
    store_view(update, place, place["latitude"], place["longitude"], data)
    await update.effective_message.reply_text(
        format_forecast(place, data),
        parse_mode=ParseMode.HTML,
        reply_markup=forecast_nav_keyboard(place["latitude"], place["longitude"]),
    )


async def resolve_city_arg(
    update: Update, city: str, *, kind: str
) -> tuple[str | None, dict | None]:
    """Retorna (cidade digitada, favorita) ou envia orientação e (None, None)."""
    city = city.strip()
    if city:
        return city, None
    user = remember_interaction(update)
    favorite = db.favorite_place(user)
    if favorite:
        return None, favorite
    message = update.effective_message
    if message:
        await message.reply_text(
            MSG_NO_CITY if kind != "cidade" else MSG_NO_FAVORITE,
            parse_mode=ParseMode.HTML,
            reply_markup=location_reply_keyboard(),
        )
    return None, None


async def send_for_favorite(update: Update, favorite: dict, *, mode: str, force: bool = False) -> None:
    lat = float(favorite["latitude"])
    lon = float(favorite["longitude"])
    try:
        data = await fetch_forecast(lat, lon, force=force)
    except WeatherError as exc:
        await _reply_error(update, exc)
        return
    place = {
        "name": favorite.get("name"),
        "admin1": favorite.get("admin1"),
        "country": favorite.get("country"),
    }
    if mode == "current":
        await send_weather_card(update, place, data, lat, lon)
    elif mode == "hourly":
        store_view(update, place, lat, lon, data)
        await update.effective_message.reply_text(
            format_hourly(place, data),
            parse_mode=ParseMode.HTML,
            reply_markup=forecast_nav_keyboard(lat, lon),
        )
    else:
        store_view(update, place, lat, lon, data)
        await update.effective_message.reply_text(
            format_forecast(place, data),
            parse_mode=ParseMode.HTML,
            reply_markup=forecast_nav_keyboard(lat, lon),
        )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_row = remember_interaction(update)
    user = update.effective_user
    name = html.escape(user.first_name) if user and user.first_name else "tudo bem"
    text = WELCOME_TEXT.format(name=name, favorite=favorite_line(user_row))
    await update.effective_message.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=location_reply_keyboard(),
    )
    await update.effective_message.reply_text(
        "Escolha uma opção:",
        reply_markup=main_menu_keyboard(),
    )


async def menu_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await start(update, context)


async def ajuda_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    remember_interaction(update)
    await update.effective_message.reply_text(
        HELP_TEXT,
        parse_mode=ParseMode.HTML,
        reply_markup=main_menu_keyboard(),
    )


async def clima_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    city, favorite = await resolve_city_arg(
        update, " ".join(context.args or []), kind="clima"
    )
    if city:
        await send_current_for_city(update, city)
    elif favorite:
        await send_for_favorite(update, favorite, mode="current")


async def horaria_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    city, favorite = await resolve_city_arg(
        update, " ".join(context.args or []), kind="horaria"
    )
    if city:
        await send_hourly_for_city(update, city)
    elif favorite:
        await send_for_favorite(update, favorite, mode="hourly")


async def previsao_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    city, favorite = await resolve_city_arg(
        update, " ".join(context.args or []), kind="previsao"
    )
    if city:
        await send_forecast_for_city(update, city)
    elif favorite:
        await send_for_favorite(update, favorite, mode="forecast")


async def cidade_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = remember_interaction(update)
    city = " ".join(context.args or []).strip()
    if not city:
        favorite = db.favorite_place(user)
        if not favorite:
            await update.effective_message.reply_text(
                MSG_NO_FAVORITE,
                parse_mode=ParseMode.HTML,
                reply_markup=location_reply_keyboard(),
            )
            return
        await update.effective_message.reply_text(
            f"⭐ Sua cidade favorita é <b>{html.escape(place_label(favorite))}</b>.\n"
            f"Fuso: <code>{html.escape(str(favorite.get('timezone') or DEFAULT_TIMEZONE))}</code>\n\n"
            "Para trocar: <code>/cidade Ji-Paraná</code>",
            parse_mode=ParseMode.HTML,
            reply_markup=main_menu_keyboard(),
        )
        return
    try:
        place = await geocode_city(city)
        data = await fetch_forecast(place["latitude"], place["longitude"])
    except WeatherError as exc:
        await _reply_error(update, exc)
        return
    ids = _user_ids(update)
    if ids is None:
        return
    tz = resolve_timezone_name(data, place["longitude"])
    db.save_favorite(ids[0], ids[1], place, place["latitude"], place["longitude"], tz)
    await update.effective_message.reply_text(
        f"⭐ Cidade favorita salva: <b>{html.escape(place_label(place))}</b>.\n"
        "Agora <code>/clima</code>, <code>/horaria</code> e <code>/previsao</code> "
        "usam essa cidade quando você não informar outra.",
        parse_mode=ParseMode.HTML,
        reply_markup=weather_actions_keyboard(
            place["latitude"], place["longitude"], is_favorite=True
        ),
    )
    await send_weather_card(
        update, place, data, place["latitude"], place["longitude"]
    )


async def alertas_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = remember_interaction(update)
    args = [a.strip() for a in (context.args or []) if a.strip()]
    ids = _user_ids(update)
    if ids is None:
        return
    if args:
        head = args[0].casefold()
        if head in {"diario", "diário", "daily"} and len(args) >= 2:
            value = args[1].casefold()
            if value in {"on", "ligar", "ativar"}:
                if not db.favorite_place(user):
                    await update.effective_message.reply_text(
                        MSG_NEED_FAVORITE_ALERTS, parse_mode=ParseMode.HTML
                    )
                    return
                user = db.set_daily_alert(ids[0], ids[1], enabled=True)
            elif value in {"off", "desligar", "desativar"}:
                user = db.set_daily_alert(ids[0], ids[1], enabled=False)
            else:
                parsed = parse_hhmm(args[1])
                if not parsed:
                    await update.effective_message.reply_text(
                        "Use um horário no formato HH:MM, por exemplo <code>/alertas diario 07:30</code>.",
                        parse_mode=ParseMode.HTML,
                    )
                    return
                if not db.favorite_place(user):
                    await update.effective_message.reply_text(
                        MSG_NEED_FAVORITE_ALERTS, parse_mode=ParseMode.HTML
                    )
                    return
                user = db.set_daily_alert(ids[0], ids[1], enabled=True, time_hhmm=parsed)
        elif head in {"mudanca", "mudança", "change"} and len(args) >= 2:
            value = args[1].casefold()
            enabled = value in {"on", "ligar", "ativar"}
            if enabled and not db.favorite_place(user):
                await update.effective_message.reply_text(
                    MSG_NEED_FAVORITE_ALERTS, parse_mode=ParseMode.HTML
                )
                return
            if value in {"on", "ligar", "ativar", "off", "desligar", "desativar"}:
                user = db.set_change_alerts(ids[0], ids[1], enabled)
        elif head in {"teste", "testar"}:
            await send_test_alert(update, user)
            return
    await update.effective_message.reply_text(
        alerts_status_text(user),
        parse_mode=ParseMode.HTML,
        reply_markup=alerts_keyboard(user),
    )


async def send_test_alert(update: Update, user: dict[str, Any] | None) -> None:
    favorite = db.favorite_place(user)
    if not favorite:
        last = (user or {}).get("last_view")
        if last and last.get("latitude") is not None:
            favorite = last
        else:
            await update.effective_message.reply_text(
                MSG_NEED_FAVORITE_ALERTS, parse_mode=ParseMode.HTML
            )
            return
    try:
        data = await fetch_forecast(float(favorite["latitude"]), float(favorite["longitude"]))
    except WeatherError as exc:
        await _reply_error(update, exc)
        return
    place = {
        "name": favorite.get("name"),
        "admin1": favorite.get("admin1"),
        "country": favorite.get("country"),
    }
    detected = detect_weather_changes(db.snapshot_from_user(user), data)
    lines = [
        "🔔 <b>Teste de alerta</b>",
        "",
        format_daily_alert(place, data),
    ]
    if detected:
        lines += ["", "<b>Mudanças detectadas agora:</b>"]
        for alert in detected:
            lines += ["", format_change_alert(place, alert)]
    else:
        lines += [
            "",
            "Nenhuma mudança brusca agora. Este é só um teste — os alertas reais "
            "chegam quando chuva, temperatura ou vento mudarem de forma relevante.",
        ]
    await update.effective_message.reply_text(
        "\n".join(lines),
        parse_mode=ParseMode.HTML,
        reply_markup=alerts_keyboard(user),
    )


async def city_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    city = (update.effective_message.text or "").strip()
    if not city or city == LOCATION_BUTTON_TEXT:
        if city == LOCATION_BUTTON_TEXT:
            await update.effective_message.reply_text(
                "📍 Toque no botão de localização do teclado para enviar o pino, "
                "ou digite o nome da cidade.",
                reply_markup=location_reply_keyboard(),
            )
        return
    await send_current_for_city(update, city)


async def unknown_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "🤷 Não conheço esse comando.\n\n" + HELP_TEXT,
        parse_mode=ParseMode.HTML,
        reply_markup=main_menu_keyboard(),
    )


async def location_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    location = update.effective_message.location
    if location is None:
        return
    lat, lon = location.latitude, location.longitude
    try:
        place, data = await load_place_and_forecast(lat, lon)
    except WeatherError as exc:
        await _reply_error(update, exc)
        return
    await send_weather_card(update, place, data, lat, lon)


async def _coords_from_callback(query) -> tuple[float, float] | None:
    raw = query.data or ""
    try:
        _, token = raw.split(":", 1)
        return parse_coords_token(token)
    except ValueError:
        await query.message.reply_text(MSG_BAD_BUTTON)
        return None


async def menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    action = (query.data or "")[2:]
    user = remember_interaction(update)
    if action in {"home", "menu"}:
        name = "tudo bem"
        if update.effective_user and update.effective_user.first_name:
            name = html.escape(update.effective_user.first_name)
        await query.message.reply_text(
            WELCOME_TEXT.format(name=name, favorite=favorite_line(user)),
            parse_mode=ParseMode.HTML,
            reply_markup=main_menu_keyboard(),
        )
        return
    if action == "help":
        await query.message.reply_text(
            HELP_TEXT, parse_mode=ParseMode.HTML, reply_markup=main_menu_keyboard()
        )
        return
    if action == "al":
        await query.message.reply_text(
            alerts_status_text(user),
            parse_mode=ParseMode.HTML,
            reply_markup=alerts_keyboard(user),
        )
        return
    if action == "fav":
        favorite = db.favorite_place(user)
        if not favorite:
            await query.message.reply_text(
                MSG_NO_FAVORITE,
                parse_mode=ParseMode.HTML,
                reply_markup=location_reply_keyboard(),
            )
            return
        await query.message.reply_text(
            f"⭐ Sua cidade favorita é <b>{html.escape(place_label(favorite))}</b>.\n"
            "Use os botões abaixo ou <code>/clima</code> para ver o tempo agora.",
            parse_mode=ParseMode.HTML,
            reply_markup=weather_actions_keyboard(
                favorite["latitude"], favorite["longitude"], is_favorite=True
            ),
        )
        return

    favorite = db.favorite_place(user)
    last = (user or {}).get("last_view")
    target = favorite or last
    if action in {"now", "hr", "5d"}:
        if not target or target.get("latitude") is None:
            await query.message.reply_text(
                MSG_NO_CITY, parse_mode=ParseMode.HTML, reply_markup=location_reply_keyboard()
            )
            return
        lat = float(target["latitude"])
        lon = float(target["longitude"])
        try:
            place, data = await load_place_and_forecast(lat, lon)
        except WeatherError as exc:
            await _reply_error(update, exc)
            return
        if target.get("name"):
            place = {
                "name": target.get("name"),
                "admin1": target.get("admin1"),
                "country": target.get("country"),
            }
        if action == "now":
            await send_weather_card(update, place, data, lat, lon)
        elif action == "hr":
            store_view(update, place, lat, lon, data)
            await query.message.reply_text(
                format_hourly(place, data),
                parse_mode=ParseMode.HTML,
                reply_markup=forecast_nav_keyboard(lat, lon),
            )
        else:
            store_view(update, place, lat, lon, data)
            await query.message.reply_text(
                format_forecast(place, data),
                parse_mode=ParseMode.HTML,
                reply_markup=forecast_nav_keyboard(lat, lon),
            )


async def weather_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    data_cb = query.data or ""
    prefix = data_cb.split(":", 1)[0]
    # Compatibilidade com o botão antigo prev:lat,lon
    if data_cb.startswith("prev:"):
        prefix = "d"
        try:
            lat, lon = parse_coords_token(data_cb[len("prev:") :])
        except ValueError:
            await query.message.reply_text(MSG_BAD_BUTTON)
            return
    else:
        parsed = await _coords_from_callback(query)
        if parsed is None:
            return
        lat, lon = parsed

    force = prefix == "r"
    try:
        place, data = await load_place_and_forecast(lat, lon, force=force)
    except WeatherError as exc:
        await _reply_error(update, exc)
        return

    user = remember_interaction(update)
    if prefix in {"n", "r"}:
        await send_weather_card(update, place, data, lat, lon, edit=(prefix == "r"))
        return
    if prefix == "h":
        store_view(update, place, lat, lon, data)
        await query.message.reply_text(
            format_hourly(place, data),
            parse_mode=ParseMode.HTML,
            reply_markup=forecast_nav_keyboard(lat, lon),
        )
        return
    if prefix == "d":
        store_view(update, place, lat, lon, data)
        await query.message.reply_text(
            format_forecast(place, data),
            parse_mode=ParseMode.HTML,
            reply_markup=forecast_nav_keyboard(lat, lon),
        )
        return
    if prefix == "f":
        ids = _user_ids(update)
        if ids is None:
            return
        tz = resolve_timezone_name(data, lon)
        db.save_favorite(ids[0], ids[1], place, lat, lon, tz)
        markup = weather_actions_keyboard(lat, lon, is_favorite=True)
        try:
            await query.edit_message_reply_markup(reply_markup=markup)
        except Exception:  # noqa: BLE001
            pass
        await query.message.reply_text(
            f"⭐ Favorita salva: <b>{html.escape(place_label(place))}</b>.",
            parse_mode=ParseMode.HTML,
        )
        return


async def alerts_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user = remember_interaction(update)
    ids = _user_ids(update)
    if ids is None:
        return
    action = (query.data or "")[3:]
    if action in {"d1", "c1"} and not db.favorite_place(user):
        await query.message.reply_text(MSG_NEED_FAVORITE_ALERTS, parse_mode=ParseMode.HTML)
        return
    if action == "d1":
        user = db.set_daily_alert(ids[0], ids[1], enabled=True)
    elif action == "d0":
        user = db.set_daily_alert(ids[0], ids[1], enabled=False)
    elif action == "c1":
        user = db.set_change_alerts(ids[0], ids[1], True)
        # primeira leitura vira baseline, sem disparar alerta imediato de temperatura
        favorite = db.favorite_place(user)
        if favorite:
            try:
                data = await fetch_forecast(float(favorite["latitude"]), float(favorite["longitude"]))
                db.save_weather_snapshot(ids[0], current_snapshot(data))
            except WeatherError:
                pass
    elif action == "c0":
        user = db.set_change_alerts(ids[0], ids[1], False)
    elif action.startswith("t") and len(action) == 5 and action[1:].isdigit():
        parsed = parse_hhmm(f"{action[1:3]}:{action[3:5]}")
        if parsed:
            if not db.favorite_place(user):
                await query.message.reply_text(
                    MSG_NEED_FAVORITE_ALERTS, parse_mode=ParseMode.HTML
                )
                return
            user = db.set_daily_alert(ids[0], ids[1], enabled=True, time_hhmm=parsed)
    elif action == "test":
        await send_test_alert(update, user)
        return
    try:
        await query.edit_message_text(
            alerts_status_text(user),
            parse_mode=ParseMode.HTML,
            reply_markup=alerts_keyboard(user),
        )
    except Exception:  # noqa: BLE001
        await query.message.reply_text(
            alerts_status_text(user),
            parse_mode=ParseMode.HTML,
            reply_markup=alerts_keyboard(user),
        )


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Erro não tratado", exc_info=context.error)
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text(
                "⚠️ Ocorreu um erro inesperado. Tente novamente em instantes."
            )
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------- #
# Jobs em segundo plano
# --------------------------------------------------------------------------- #
async def daily_alert_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    users = db.users_with_daily_alerts()
    if not users:
        return
    cache: dict[tuple[float, float], dict] = {}
    for user in users:
        tz = zoneinfo_or_default(user.get("timezone") or DEFAULT_TIMEZONE)
        now_local = datetime.now(tz)
        if not should_send_daily_alert(
            now_local, user.get("daily_alert_time") or db.DEFAULT_DAILY_TIME, user.get("last_daily_sent_date")
        ):
            continue
        lat, lon = float(user["lat"]), float(user["lon"])
        key = coord_key(lat, lon)
        try:
            if key not in cache:
                cache[key] = await fetch_forecast(lat, lon)
            data = cache[key]
        except WeatherError as exc:
            logger.warning("Alerta diário: falha ao buscar clima de %s: %s", user.get("city_name"), exc)
            continue
        place = db.favorite_place(user) or {"name": user.get("city_name") or "Sua cidade"}
        try:
            await context.bot.send_message(
                chat_id=user["chat_id"],
                text=format_daily_alert(place, data),
                parse_mode=ParseMode.HTML,
            )
            db.mark_daily_sent(user["user_id"], now_local.date().isoformat())
        except Exception as exc:  # noqa: BLE001
            logger.warning("Falha ao enviar alerta diário para %s: %s", user["user_id"], exc)


async def change_alert_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    users = db.users_with_change_alerts()
    if not users:
        return
    cache: dict[tuple[float, float], dict] = {}
    now = datetime.now(timezone.utc)
    for user in users:
        lat, lon = float(user["lat"]), float(user["lon"])
        key = coord_key(lat, lon)
        try:
            if key not in cache:
                cache[key] = await fetch_forecast(lat, lon)
            data = cache[key]
        except WeatherError as exc:
            logger.warning(
                "Alerta de mudança: falha ao buscar clima de %s: %s", user.get("city_name"), exc
            )
            continue
        previous = db.snapshot_from_user(user)
        alerts = detect_weather_changes(previous, data)
        db.save_weather_snapshot(user["user_id"], current_snapshot(data))
        place = db.favorite_place(user) or {"name": user.get("city_name") or "Sua cidade"}
        for alert in alerts:
            if db.cooldown_active(
                user["user_id"], alert["type"], hours=ALERT_COOLDOWN_HOURS, now=now
            ):
                logger.info(
                    "Alerta %s suprimido por cooldown para usuário %s.",
                    alert["type"],
                    user["user_id"],
                )
                continue
            try:
                await context.bot.send_message(
                    chat_id=user["chat_id"],
                    text=format_change_alert(place, alert),
                    parse_mode=ParseMode.HTML,
                )
                db.set_cooldown(user["user_id"], alert["type"], now)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Falha ao enviar alerta de mudança para %s: %s", user["user_id"], exc
                )


def schedule_jobs(app: Application) -> bool:
    jq = app.job_queue
    if jq is None:
        logger.error(
            "JobQueue indisponível. Instale python-telegram-bot[webhooks,job-queue] "
            "para alertas diários e de mudança."
        )
        return False
    jq.run_repeating(daily_alert_job, interval=DAILY_ALERT_INTERVAL, first=20, name="daily-alerts")
    jq.run_repeating(
        change_alert_job, interval=CHANGE_ALERT_INTERVAL, first=45, name="change-alerts"
    )
    logger.info("JobQueue ativo: alerta diário a cada 60s e mudança a cada 30 min.")
    return True


def build_application(token: str) -> Application:
    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler(["start"], start))
    app.add_handler(CommandHandler(["menu"], menu_command))
    app.add_handler(CommandHandler(["ajuda", "help"], ajuda_command))
    app.add_handler(CommandHandler("clima", clima_command))
    app.add_handler(CommandHandler("horaria", horaria_command))
    app.add_handler(CommandHandler("previsao", previsao_command))
    app.add_handler(CommandHandler("cidade", cidade_command))
    app.add_handler(CommandHandler("alertas", alertas_command))
    app.add_handler(MessageHandler(filters.LOCATION, location_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, city_text))
    app.add_handler(MessageHandler(filters.COMMAND, unknown_command))
    app.add_handler(CallbackQueryHandler(menu_callback, pattern=r"^m:"))
    app.add_handler(CallbackQueryHandler(alerts_callback, pattern=r"^al:"))
    app.add_handler(CallbackQueryHandler(weather_callback, pattern=r"^(h|d|r|f|n|prev):"))
    app.add_error_handler(error_handler)
    app.post_init = _post_init
    app.post_shutdown = _post_shutdown
    return app


async def _post_init(app: Application) -> None:
    get_http_client()
    db.init_db()
    try:
        await app.bot.set_my_commands(BOT_COMMANDS_PT, language_code="pt")
        await app.bot.set_my_commands(BOT_COMMANDS_PT)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Não foi possível registrar os comandos do bot: %s", exc)
    schedule_jobs(app)
    logger.info("Cliente HTTP compartilhado iniciado.")


async def _post_shutdown(app: Application) -> None:
    await close_http_client()
    db.close_db()
    logger.info("Cliente HTTP compartilhado encerrado.")


# --------------------------------------------------------------------------- #
# Modo de execução: webhook (nuvem) ou polling (local)
# --------------------------------------------------------------------------- #
def webhook_path_for(token: str) -> str:
    """Caminho secreto derivado do token (não revela o token)."""
    digest = hashlib.sha256(("weather-bot:" + token).encode("utf-8")).hexdigest()
    return "webhook/" + digest[:32]


def resolve_run_config(env: dict[str, str] | None = None, token: str = "") -> dict:
    """Decide entre webhook e polling a partir das variáveis de ambiente."""
    env = os.environ if env is None else env
    webhook_url = (env.get("WEBHOOK_URL") or "").strip().rstrip("/")
    try:
        port = int((env.get("PORT") or "10000").strip())
    except ValueError:
        port = 10000
    if not webhook_url:
        return {"mode": "polling"}
    if not webhook_url.startswith("https://"):
        raise ValueError("WEBHOOK_URL deve começar com https://")
    path = (env.get("WEBHOOK_PATH") or "").strip().strip("/") or webhook_path_for(token)
    return {
        "mode": "webhook",
        "listen": "0.0.0.0",
        "port": port,
        "url_path": path,
        "webhook_url": f"{webhook_url}/{path}",
        "secret_token": hashlib.sha256(("secret:" + token).encode("utf-8")).hexdigest()[:32],
    }


def install_health_route() -> None:
    """Faz o servidor webhook responder 'ok' em GET / (health check das plataformas)."""
    try:
        import tornado.web
        from telegram.ext._utils import webhookhandler
    except ImportError:  # pragma: no cover
        logger.warning("Não foi possível adicionar a rota de health check.")
        return

    class HealthHandler(tornado.web.RequestHandler):
        def get(self) -> None:
            self.set_header("Content-Type", "text/plain; charset=utf-8")
            self.write("ok")

        def head(self) -> None:
            self.set_status(200)

    app_cls = webhookhandler.WebhookAppClass
    if getattr(app_cls, "_health_route_installed", False):
        return
    original_init = app_cls.__init__

    def init_with_health(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        self.add_handlers(r".*", [(r"/", HealthHandler), (r"/healthz", HealthHandler)])

    app_cls.__init__ = init_with_health
    app_cls._health_route_installed = True


def main() -> None:
    load_dotenv()
    token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    if not token or token == "cole_seu_token_do_botfather_aqui":
        print(
            "❌ TELEGRAM_BOT_TOKEN não encontrado.\n"
            "Crie um arquivo .env na pasta do bot (copie o .env.example) e coloque nele:\n"
            "TELEGRAM_BOT_TOKEN=seu_token_do_botfather",
            file=sys.stderr,
        )
        sys.exit(1)

    try:
        config = resolve_run_config(token=token)
    except ValueError as exc:
        print(f"❌ Configuração inválida: {exc}", file=sys.stderr)
        sys.exit(1)

    db.init_db()
    app = build_application(token)
    if config["mode"] == "webhook":
        install_health_route()
        logger.info("Bot iniciado em modo webhook na porta %s.", config["port"])
        app.run_webhook(
            listen=config["listen"],
            port=config["port"],
            url_path=config["url_path"],
            webhook_url=config["webhook_url"],
            secret_token=config["secret_token"],
            allowed_updates=Update.ALL_TYPES,
        )
    else:
        logger.info("Bot iniciado em modo polling. Pressione Ctrl+C para parar.")
        app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
