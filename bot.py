#!/usr/bin/env python3
"""Bot de clima para o Telegram (pt-BR).

Usa a API gratuita Open-Meteo (geocodificação + previsão), sem chave de API.
A única configuração necessária é o TELEGRAM_BOT_TOKEN (token do @BotFather).
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import os
import sys
import time
from collections import OrderedDict
from datetime import date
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
REVERSE_GEOCODE_URL = "https://nominatim.openstreetmap.org/reverse"
HTTP_TIMEOUT = 10.0
REVERSE_GEOCODE_TIMEOUT = 2.5  # Nominatim lento nunca deve atrasar a resposta
CALLBACK_PREFIX = "prev:"
CACHE_TTL = 3600.0  # 1 hora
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

_http_client: httpx.AsyncClient | None = None


def get_http_client() -> httpx.AsyncClient:
    """Retorna o cliente HTTP compartilhado (conexões TLS reaproveitadas)."""
    global _http_client
    if _http_client is None or _http_client.is_closed:
        _http_client = httpx.AsyncClient(
            timeout=HTTP_TIMEOUT,
            headers={"User-Agent": "telegram-weather-bot/1.0 (pt-BR)"},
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


async def _get_json(url: str, params: dict, timeout: float | None = None) -> dict:
    client = get_http_client()
    kwargs = {} if timeout is None else {"timeout": timeout}
    try:
        response = await client.get(url, params=params, **kwargs)
        response.raise_for_status()
        return response.json()
    except httpx.TimeoutException as exc:
        raise WeatherError(MSG_TIMEOUT) from exc
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Falha ao consultar %s: %s", url, exc)
        raise WeatherError(MSG_API_ERROR) from exc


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
    data = await _get_json(
        GEOCODING_URL,
        {"name": city, "count": 1, "language": "pt", "format": "json"},
    )
    results = data.get("results") or []
    # "Belém, PA" pode não ser encontrado; tenta só a parte antes da vírgula.
    if not results and "," in city:
        data = await _get_json(
            GEOCODING_URL,
            {"name": city.split(",")[0].strip(), "count": 1, "language": "pt", "format": "json"},
        )
        results = data.get("results") or []
    if not results:
        raise CityNotFoundError(city)
    return results[0]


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
            timeout=REVERSE_GEOCODE_TIMEOUT,
        )
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.info("Geocodificação reversa indisponível: %s", exc)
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


async def fetch_forecast(lat: float, lon: float) -> dict:
    """Busca tempo atual + previsão diária de 5 dias."""
    return await _get_json(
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
    )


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
        f"☔ Probabilidade de chuva: {fmt_number(today('precipitation_probability_max'), '%')}",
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
            f"☔ Chance de chuva: {fmt_number(val('precipitation_probability_max'), '%')}",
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
