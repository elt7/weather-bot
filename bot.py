#!/usr/bin/env python3
"""Bot de clima para o Telegram (pt-BR).

Usa a API gratuita Open-Meteo (geocodificação + previsão), sem chave de API.
Se a Open-Meteo falhar (limite, rede, timeout ou payload inválido), o bot
recorre automaticamente ao MET Norway (previsão) e ao Nominatim (cidades).
A única configuração necessária é o TELEGRAM_BOT_TOKEN (token do @BotFather).
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import math
import os
import sys
import time
from collections import OrderedDict
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx
from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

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
USER_AGENT = "telegram-weather-bot/1.1 (+https://github.com/elt7/weather-bot)"
HTTP_TIMEOUT = 10.0
REVERSE_GEOCODE_TIMEOUT = 2.5  # Nominatim lento nunca deve atrasar a resposta
CALLBACK_PREFIX = "prev:"
CACHE_TTL = 3600.0  # 1 hora
FORECAST_CACHE_TTL = 600.0  # 10 minutos
CACHE_MAXSIZE = 1000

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

WELCOME_TEXT = (
    "👋 Olá, {name}! Eu sou o seu <b>bot de clima</b>.\n\n"
    "Posso te mostrar o <b>tempo atual</b>, a <b>sensação térmica</b> e a "
    "<b>previsão para os próximos 5 dias</b> de qualquer lugar.\n\n"
    "<b>Como usar:</b>\n"
    "• Digite o nome de uma cidade, por exemplo: <code>Manaus</code>\n"
    "• <code>/clima Manaus</code> — tempo atual\n"
    "• <code>/previsao Manaus</code> — previsão de 5 dias\n"
    "• Envie sua <b>localização</b> 📍 (clipe 📎 → Localização) para ver o clima onde você está\n"
    "• <code>/ajuda</code> — mostra esta ajuda novamente"
)

MSG_CITY_NOT_FOUND = (
    "😕 Não encontrei a cidade <b>{city}</b>.\n"
    "Confira se o nome está escrito corretamente ou tente incluir o estado/país, "
    "por exemplo: <code>Belém, PA</code>."
)
MSG_NO_CITY = (
    "🤔 Qual cidade você quer consultar?\n"
    "Use, por exemplo: <code>{cmd} Manaus</code> ou apenas digite o nome da cidade."
)
MSG_TIMEOUT = "⏳ O serviço de clima demorou demais para responder. Tente novamente em alguns instantes."
MSG_API_ERROR = "⚠️ Não consegui obter os dados do clima agora. Tente novamente mais tarde."
MSG_BAD_BUTTON = "⚠️ Não consegui ler os dados deste botão. Faça uma nova consulta, por favor."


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


# --------------------------------------------------------------------------- #
# Acesso às APIs
# --------------------------------------------------------------------------- #
class TTLCache:
    """Cache em memória simples com validade (TTL) e tamanho máximo (LRU)."""

    def __init__(self, ttl: float = CACHE_TTL, maxsize: int = CACHE_MAXSIZE) -> None:
        self.ttl = ttl
        self.maxsize = maxsize
        self._data: OrderedDict[Any, tuple[float, Any]] = OrderedDict()
        self.hits = 0
        self.misses = 0

    def get(self, key: Any) -> Any | None:
        item = self._data.get(key)
        if item is None:
            self.misses += 1
            return None
        expires, value = item
        if expires < time.monotonic():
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


def remember_place(lat: float, lon: float, place: dict) -> None:
    if place.get("name") and place.get("name") != "Sua localização":
        place_cache.set(coord_key(lat, lon), dict(place))


def _status_label(status: int | None) -> str:
    return str(status) if status is not None else "n/a"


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
    try:
        response = await client.get(url, params=params, **kwargs)
    except httpx.TimeoutException as exc:
        raise ProviderError(provider, f"timeout: {exc}", timeout=True) from exc
    except httpx.HTTPError as exc:
        raise ProviderError(provider, f"erro de rede: {exc}") from exc

    status = response.status_code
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
            retryable = exc.timeout or (exc.status is not None and exc.status >= 429)
            if attempt == 0 and retryable:
                logger.warning(
                    "Nominatim Search falhou (HTTP %s): %s. Tentando novamente.",
                    _status_label(exc.status),
                    exc,
                )
                await asyncio.sleep(1.1)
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
    cached = geocode_cache.get(cache_key)
    if cached is not None:
        return dict(cached)
    place = await _geocode_city_uncached(city)
    geocode_cache.set(cache_key, dict(place))
    remember_place(place["latitude"], place["longitude"], place)
    return place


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
            await asyncio.sleep(1.1)  # política do Nominatim: no máximo 1 req/s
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
    fallback = {"name": "Sua localização"}
    cached = place_cache.get(coord_key(lat, lon))
    if cached is not None:
        return dict(cached)
    try:
        response = await get_http_client().get(
            REVERSE_GEOCODE_URL,
            params={
                "lat": lat,
                "lon": lon,
                "format": "jsonv2",
                "zoom": 10,
                "accept-language": "pt-BR",
            },
            headers=nominatim_headers(),
            timeout=REVERSE_GEOCODE_TIMEOUT,
        )
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        logger.info(
            "Geocodificação reversa Nominatim indisponível (HTTP %s): %s",
            _status_label(status),
            exc,
        )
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
            "weather_code,wind_speed_10m",
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,"
            "apparent_temperature_max,apparent_temperature_min,precipitation_probability_max",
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
    current = {
        "temperature_2m": temp,
        "relative_humidity_2m": humidity,
        "apparent_temperature": apparent_temperature(temp, humidity, wind_kmh),
        "weather_code": met_symbol_to_wmo(_step_symbol(current_step.get("data") or {})),
        "wind_speed_10m": wind_kmh,
    }

    days: OrderedDict[str, dict[str, Any]] = OrderedDict()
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
        "timezone_offset_hours": offset,
        "current": current,
        "daily": daily,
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


async def fetch_forecast(lat: float, lon: float) -> dict:
    """Busca tempo atual + previsão diária de 5 dias, com cache e fallback."""
    key = coord_key(lat, lon)
    cached = forecast_cache.get(key)
    if cached is not None:
        logger.info(
            "Cache de previsão HIT para (%.4f, %.4f); nenhuma API de clima foi consultada.",
            key[0],
            key[1],
        )
        return cached

    primary_error: ProviderError | None = None
    try:
        data, status = await _fetch_open_meteo_forecast(lat, lon)
        data = dict(data)
        data["provider"] = "Open-Meteo"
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
def format_current(place: dict, data: dict) -> str:
    current = data.get("current") or {}
    daily = data.get("daily") or {}

    def today(key: str):
        values = daily.get(key) or []
        return values[0] if values else None

    lines = [
        f"📍 <b>{html.escape(place_label(place))}</b>",
        "",
        f"🌡️ <b>Agora:</b> {describe_weather(current.get('weather_code'))}",
        f"🌡️ Temperatura: <b>{fmt_temp(current.get('temperature_2m'))}</b>",
        f"🥵 Sensação térmica: <b>{fmt_temp(current.get('apparent_temperature'))}</b>",
        f"💧 Umidade: {fmt_number(current.get('relative_humidity_2m'), '%')}",
        f"💨 Vento: {fmt_number(current.get('wind_speed_10m'), 'km/h', 1)}",
        "",
        f"📅 <b>Hoje:</b> mín. {fmt_temp(today('temperature_2m_min'))} / "
        f"máx. {fmt_temp(today('temperature_2m_max'))}",
        format_rain(daily, 0),
    ]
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
    return "\n".join(lines)


def forecast_button(lat: float, lon: float) -> InlineKeyboardMarkup:
    data = f"{CALLBACK_PREFIX}{lat:.4f},{lon:.4f}"
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("📅 Previsão 5 dias", callback_data=data)]]
    )


# --------------------------------------------------------------------------- #
# Handlers do Telegram
# --------------------------------------------------------------------------- #
async def _reply_error(update: Update, exc: WeatherError) -> None:
    if isinstance(exc, CityNotFoundError):
        text = MSG_CITY_NOT_FOUND.format(city=html.escape(str(exc)))
    else:
        text = str(exc)
    message = update.effective_message
    if message:
        await message.reply_text(text, parse_mode=ParseMode.HTML)


async def send_current_for_city(update: Update, city: str) -> None:
    try:
        place = await geocode_city(city)
        data = await fetch_forecast(place["latitude"], place["longitude"])
    except WeatherError as exc:
        await _reply_error(update, exc)
        return
    await update.effective_message.reply_text(
        format_current(place, data),
        parse_mode=ParseMode.HTML,
        reply_markup=forecast_button(place["latitude"], place["longitude"]),
    )


async def send_forecast_for_city(update: Update, city: str) -> None:
    try:
        place = await geocode_city(city)
        data = await fetch_forecast(place["latitude"], place["longitude"])
    except WeatherError as exc:
        await _reply_error(update, exc)
        return
    await update.effective_message.reply_text(
        format_forecast(place, data), parse_mode=ParseMode.HTML
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    name = html.escape(user.first_name) if user and user.first_name else "tudo bem"
    await update.effective_message.reply_text(
        WELCOME_TEXT.format(name=name), parse_mode=ParseMode.HTML
    )


async def clima_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    city = " ".join(context.args or []).strip()
    if not city:
        await update.effective_message.reply_text(
            MSG_NO_CITY.format(cmd="/clima"), parse_mode=ParseMode.HTML
        )
        return
    await send_current_for_city(update, city)


async def previsao_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    city = " ".join(context.args or []).strip()
    if not city:
        await update.effective_message.reply_text(
            MSG_NO_CITY.format(cmd="/previsao"), parse_mode=ParseMode.HTML
        )
        return
    await send_forecast_for_city(update, city)


async def city_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    city = (update.effective_message.text or "").strip()
    if not city:
        return
    await send_current_for_city(update, city)


async def unknown_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "🤷 Não conheço esse comando.\n\n" + WELCOME_TEXT.format(name="tudo bem"),
        parse_mode=ParseMode.HTML,
    )


async def location_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    location = update.effective_message.location
    if location is None:
        return
    lat, lon = location.latitude, location.longitude
    # Busca o clima e o nome do lugar ao mesmo tempo.
    forecast_result, place_result = await asyncio.gather(
        fetch_forecast(lat, lon), reverse_geocode_bounded(lat, lon), return_exceptions=True
    )
    if isinstance(forecast_result, WeatherError):
        await _reply_error(update, forecast_result)
        return
    if isinstance(forecast_result, BaseException):
        raise forecast_result
    data = forecast_result
    place = place_result if isinstance(place_result, dict) else {"name": "Sua localização"}
    await update.effective_message.reply_text(
        format_current(place, data),
        parse_mode=ParseMode.HTML,
        reply_markup=forecast_button(lat, lon),
    )


async def forecast_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    try:
        lat_s, lon_s = (query.data or "")[len(CALLBACK_PREFIX):].split(",")
        lat, lon = float(lat_s), float(lon_s)
    except ValueError:
        await query.message.reply_text(MSG_BAD_BUTTON)
        return

    # Se o lugar já é conhecido (consulta anterior ou localização), não chama o Nominatim.
    cached_place = place_cache.get(coord_key(lat, lon))
    if cached_place is not None:
        place = dict(cached_place)
        try:
            data = await fetch_forecast(lat, lon)
        except WeatherError as exc:
            await _reply_error(update, exc)
            return
    else:
        forecast_result, place_result = await asyncio.gather(
            fetch_forecast(lat, lon), reverse_geocode_bounded(lat, lon), return_exceptions=True
        )
        if isinstance(forecast_result, WeatherError):
            await _reply_error(update, forecast_result)
            return
        if isinstance(forecast_result, BaseException):
            raise forecast_result
        data = forecast_result
        place = place_result if isinstance(place_result, dict) else {"name": "Sua localização"}
    if place.get("name") == "Sua localização":
        place = {"name": f"Coordenadas {lat:.2f}, {lon:.2f}".replace(".", ",")}
    await query.message.reply_text(format_forecast(place, data), parse_mode=ParseMode.HTML)
    return


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Erro não tratado", exc_info=context.error)
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text(
                "⚠️ Ocorreu um erro inesperado. Tente novamente em instantes."
            )
        except Exception:  # noqa: BLE001
            pass


def build_application(token: str) -> Application:
    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler(["start", "ajuda", "help"], start))
    app.add_handler(CommandHandler("clima", clima_command))
    app.add_handler(CommandHandler("previsao", previsao_command))
    app.add_handler(MessageHandler(filters.LOCATION, location_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, city_text))
    app.add_handler(MessageHandler(filters.COMMAND, unknown_command))
    app.add_handler(CallbackQueryHandler(forecast_callback, pattern=f"^{CALLBACK_PREFIX}"))
    app.add_error_handler(error_handler)
    app.post_init = _post_init
    app.post_shutdown = _post_shutdown
    return app


async def _post_init(app: Application) -> None:
    get_http_client()
    logger.info("Cliente HTTP compartilhado iniciado.")


async def _post_shutdown(app: Application) -> None:
    await close_http_client()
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
