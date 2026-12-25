"""
Мост Telegram <-> ВКонтакте.

Требования: aiogram >= 3.4, vk_api, requests, python-dotenv.

Оформление (переключается флагами в блоке «НАСТРОЙКИ»):
  1. Заголовок автора только при его смене (HEADER_ONLY_ON_CHANGE).
  2. Однострочный формат «Имя (TG): текст» (INLINE_HEADER).
  3. Нативная сворачиваемая цитата в Telegram (TG_NATIVE_QUOTE).
  4. Жирное имя и курсивная цитата в ВК через format_data (VK_FORMATTING).
  5. Цветная метка источника (SOURCE_MARK_TG / SOURCE_MARK_VK).
  6. Нативные ответы в обе стороны (NATIVE_REPLIES).
"""

import asyncio
import html
import json
import logging
import os
import re
import secrets
import threading
import time
from collections import OrderedDict, defaultdict
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Optional

import requests
import vk_api

from aiogram import Bot, Dispatcher
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import (
    BufferedInputFile,
    InputMediaPhoto,
    Message,
    ReplyParameters,
)
from dotenv import load_dotenv
from vk_api.bot_longpoll import VkBotEventType, VkBotLongPoll
from vk_api.exceptions import ApiError


# =========================================================
# НАСТРОЙКИ
# =========================================================

BASE_DIR = Path(__file__).resolve().parent

load_dotenv(BASE_DIR / ".env")

TG_BOT_TOKEN = os.getenv("TG_BOT_TOKEN")
TG_CHAT_ID = int(os.getenv("TG_CHAT_ID", "0"))

VK_TOKEN = os.getenv("VK_TOKEN")
VK_GROUP_ID = int(os.getenv("VK_GROUP_ID", "0"))

# peer_id беседы VK = 2000000000 + номер беседы.
# Для совместимости со старым .env поддерживается и VK_CHAT_ID.
VK_PEER_ID = int(
    os.getenv("VK_PEER_ID") or os.getenv("VK_CHAT_ID") or "0"
)

VK_API_VERSION = "5.199"

# ---- Оформление -----------------------------------------

# (1) Показывать заголовок автора только при смене автора
# или после паузы. False — заголовок у каждого сообщения.
HEADER_ONLY_ON_CHANGE = True
HEADER_PAUSE = 120  # секунд тишины, после которых заголовок повторяется

# (2) Однострочный формат вместо отдельной строки заголовка:
# «✈️ Александр (TG): текст» вместо «✈️ Александр · Telegram ➡️ ВК».
INLINE_HEADER = False

# (3) Цитата в Telegram как сворачиваемый blockquote.
# False — простые строки с чертой.
TG_NATIVE_QUOTE = True

# (4) Жирное имя и курсив в цитате в ВК (format_data).
VK_FORMATTING = True

# (5) Метки источника сообщения.
SOURCE_MARK_TG = "✈️"   # сообщение пришло из Telegram
SOURCE_MARK_VK = "🟦"   # сообщение пришло из ВК

# (6) Нативные ответы: если цель ответа известна мосту, ответ
# оформляется настоящей цитатой мессенджера, а не текстом.
# Соответствия хранятся в памяти и теряются при перезапуске —
# тогда используется текстовая цитата.
NATIVE_REPLIES = True

QUOTE_MARK = "┃"
QUOTE_LIMIT = 120        # длина текстовой цитаты в ВК
TG_QUOTE_LIMIT = 300     # длина цитаты в Telegram (она сворачивается)

# ---- Лимиты ---------------------------------------------

TG_TEXT_LIMIT = 4000     # лимит Telegram 4096
TG_CAPTION_LIMIT = 1024
VK_TEXT_LIMIT = 4000     # лимит VK 4096
MAX_PHOTOS = 10          # и в VK, и в Telegram
VK_UPLOAD_CHUNK = 5      # VK принимает до 5 файлов за загрузку
MAX_LINKS = 5000         # сколько соответствий сообщений помнить

# Ожидание остальных фото Telegram-альбома (секунды)
ALBUM_WAIT = 1.0

# Повторные попытки и сетевые таймауты
RETRY_ATTEMPTS = 3
VK_RETRY_CODES = {6, 9, 10, 29}  # rate limit, flood, внутренняя ошибка VK
HTTP_CONNECT_TIMEOUT = 10
HTTP_READ_TIMEOUT = 25
VK_LP_WAIT = 25
VK_LP_READ_TIMEOUT = 35
VK_INIT_TIMEOUT = 30

# Очереди и ограничения памяти
QUEUE_MAXSIZE = 1000
SHUTDOWN_DRAIN_TIMEOUT = 10.0
MAX_PHOTO_BYTES = 25 * 1024 * 1024
MAX_CACHED_NAMES = 5000
FAILURE_NOTICE_PREFIX = "⚠️ Мост:"

if not all([
    TG_BOT_TOKEN,
    VK_TOKEN,
    TG_CHAT_ID,
    VK_GROUP_ID,
    VK_PEER_ID,
]):
    raise RuntimeError(
        "Проверьте настройки TG_BOT_TOKEN, TG_CHAT_ID, "
        "VK_TOKEN, VK_GROUP_ID и VK_CHAT_ID (или VK_PEER_ID) в файле .env"
    )


# =========================================================
# ЛОГИРОВАНИЕ
# =========================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)

logger = logging.getLogger(__name__)


# =========================================================
# ИНИЦИАЛИЗАЦИЯ
# =========================================================

class TimeoutSession(requests.Session):
    """HTTP-сессия с обязательным таймаутом (vk_api по умолчанию его не ставит)."""

    def __init__(self, connect_timeout=HTTP_CONNECT_TIMEOUT, read_timeout=HTTP_READ_TIMEOUT):
        super().__init__()
        self.default_timeout = (connect_timeout, read_timeout)

    def request(self, method, url, **kwargs):
        kwargs.setdefault("timeout", self.default_timeout)
        return super().request(method, url, **kwargs)


# Сетевые клиенты создаются в init_api_clients() / init_longpoll_client(),
# а не при импорте модуля: импорт для тестов не должен ходить в сеть.
bot: Optional[Bot] = None
dp = Dispatcher()
vk_session: Optional[vk_api.VkApi] = None
vk_api_session: Optional[TimeoutSession] = None
vk = None
vk_longpoll: Optional[VkBotLongPoll] = None

# Не допускаем одновременного обращения к VK API
# из нескольких обработчиков.
vk_lock = asyncio.Lock()

# Кэш имён пользователей и сообществ VK (ограничен по размеру).
user_names = OrderedDict()

# Очереди в обе стороны ограничены, чтобы при долгом сбое API
# не съедать всю память сервера.
# Элемент tg_queue — список сообщений (одно сообщение или альбом),
# элемент vk_queue — словарь сообщения VK.
tg_queue: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_MAXSIZE)
vk_queue: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_MAXSIZE)

# Буферы для сборки Telegram-альбомов.
album_buffers = defaultdict(list)
album_tasks = {}

# Кто последним показан в ленте: направление -> (ключ автора, время).
# None означает, что ленту прервало «чужое» сообщение.
header_state = {"tg2vk": None, "vk2tg": None}


def init_api_clients():
    """Создаёт неблокирующий Bot и клиент VK API (сетевых вызовов нет)."""
    global bot, vk_session, vk_api_session, vk

    if bot is None:
        bot = Bot(token=TG_BOT_TOKEN)

    if vk_session is None:
        vk_api_session = TimeoutSession()
        vk_session = vk_api.VkApi(
            token=VK_TOKEN,
            api_version=VK_API_VERSION,
            session=vk_api_session,
        )
        vk = vk_session.get_api()


def init_longpoll_client():
    """Синхронно инициализирует Long Poll (вызывать через run_blocking)."""
    global vk_longpoll

    if vk_session is None:
        init_api_clients()

    lp = VkBotLongPoll(vk_session, VK_GROUP_ID, wait=VK_LP_WAIT)
    lp.session.close()
    lp.session = TimeoutSession(read_timeout=VK_LP_READ_TIMEOUT)
    vk_longpoll = lp
    return lp


def close_http_clients():
    """Закрывает HTTP-сессии, чтобы разблокировать ожидающие сокеты."""
    for session in (
        vk_longpoll.session if vk_longpoll is not None else None,
        vk_api_session,
        media_http_session,
    ):
        if session is not None:
            try:
                session.close()
            except Exception:
                pass


# =========================================================
# СООТВЕТСТВИЯ СООБЩЕНИЙ (для нативных ответов и цитат)
# =========================================================

@dataclass
class Link:
    """Одно и то же сообщение в Telegram и в ВК."""

    tg_id: Optional[int]       # id сообщения в Telegram
    vk_cmid: Optional[int]     # conversation_message_id в ВК
    author: str                # настоящий автор
    text: str                  # текст (для текстовой цитаты)


links_by_tg = OrderedDict()
links_by_vk = OrderedDict()


def _trim(store, limit=MAX_LINKS):
    while len(store) > limit:
        store.popitem(last=False)


def remember_link(link, tg_ids):
    """Запоминает соответствие для всех id сообщений Telegram."""

    for tg_id in tg_ids:
        links_by_tg[tg_id] = link

    if link.vk_cmid is not None:
        links_by_vk[link.vk_cmid] = link

    _trim(links_by_tg)
    _trim(links_by_vk)


# =========================================================
# ОБЩИЕ ФУНКЦИИ
# =========================================================

class VkSendError(RuntimeError):
    """Ошибка отправки, возвращённая VK внутри ответа messages.send."""

    def __init__(self, code, description):
        super().__init__(f"{code}: {description}")
        self.code = code


class VkUploadError(RuntimeError):
    """Некорректный или временный ответ сервера загрузки фотографий VK."""


def _set_future_result(future, result=None, exc=None):
    if future.done():
        return
    if exc is not None:
        future.set_exception(exc)
    else:
        future.set_result(result)


async def run_blocking(function, *args, **kwargs):
    """
    Запускает синхронный сетевой вызов в отдельном daemon-потоке.

    В отличие от asyncio.to_thread, потоки не входят в пул исполнителя,
    который Python обязательно ожидает перед завершением процесса.
    При остановке сервис не висит до конца HTTP-таймаута.
    """
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def deliver(result=None, exc=None):
        if loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(
                _set_future_result, future, result, exc
            )
        except RuntimeError:
            # Цикл событий уже закрыт при завершении процесса.
            pass

    def runner():
        try:
            result = function(*args, **kwargs)
        except BaseException as exc:
            deliver(None, exc)
        else:
            deliver(result, None)

    thread = threading.Thread(
        target=runner,
        name="vk-blocking-io",
        daemon=True,
    )
    thread.start()
    return await future


async def vk_call(function, *args, **kwargs):
    """Выполняет синхронный вызов VK API последовательно и вне event loop."""
    async with vk_lock:
        return await run_blocking(function, *args, **kwargs)


def safe_error_text(exc):
    """Текст ошибки без URL-ключей Long Poll и токенов доступа."""
    text = str(exc)
    text = re.sub(r"(\bkey=)[^&\s]+", r"\1<hidden>", text)
    text = re.sub(r"(\baccess_token=)[^&\s]+", r"\1<hidden>", text)
    return text[:300]


def retry_delay(exc, attempt):
    """
    Возвращает паузу перед повтором или None,
    если ошибку повторять бессмысленно.
    """
    if isinstance(exc, TelegramRetryAfter):
        return exc.retry_after + 1

    if isinstance(
        exc,
        (
            TelegramNetworkError,
            TelegramServerError,
            requests.RequestException,
            VkUploadError,
            TimeoutError,
            asyncio.TimeoutError,
        ),
    ):
        return 2 * attempt

    if (
        isinstance(exc, (ApiError, VkSendError))
        and exc.code in VK_RETRY_CODES
    ):
        return 2 * attempt

    if type(exc).__name__ == "ApiHttpError":
        return 2 * attempt

    return None


async def retry(function, *args, **kwargs):
    """
    Вызывает асинхронную функцию с повторами при временных ошибках.
    random_id создаётся до вызова, поэтому при повторе VK не создаст
    дубликат сообщения.
    """
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        try:
            return await function(*args, **kwargs)

        except asyncio.CancelledError:
            raise

        except Exception as exc:
            delay = retry_delay(exc, attempt)

            if delay is None or attempt == RETRY_ATTEMPTS:
                raise

            logger.warning(
                "Временная ошибка (%s: %s), попытка %s/%s, пауза %s с",
                type(exc).__name__,
                safe_error_text(exc),
                attempt,
                RETRY_ATTEMPTS,
                delay,
            )

            await asyncio.sleep(delay)


def split_text(text, limit=4000):
    """Разбивает длинный текст на части."""
    if not text:
        return []

    return [
        text[i:i + limit]
        for i in range(0, len(text), limit)
    ]


def chunk_body(body, first_limit, limit):
    """
    Делит текст на части: первая часть короче, потому что
    вместе с ней уходят заголовок и цитата.
    """
    if not body:
        return []

    first_limit = max(first_limit, 1)

    return [body[:first_limit]] + split_text(body[first_limit:], limit)


def short(text, limit):
    """Сжимает пробелы и переносы и обрезает текст цитаты."""
    text = " ".join((text or "").split())

    if len(text) <= limit:
        return text

    return text[:limit - 1].rstrip() + "…"


def utf16_len(text):
    """Длина строки в UTF-16 (так считает format_data в ВК)."""
    return len(text.encode("utf-16-le")) // 2


def header_needed(direction, author_key):
    """
    Решает, нужен ли заголовок автора (правка 1).
    Обновляет состояние ленты.
    """
    now = time.monotonic()
    state = header_state.get(direction)

    needed = (
        state is None
        or state[0] != author_key
        or now - state[1] > HEADER_PAUSE
    )

    header_state[direction] = (author_key, now)

    return needed


# =========================================================
# РАСПОЗНАВАНИЕ СООБЩЕНИЙ МОСТА
# =========================================================

_MARK = "(?:✈\ufe0f?|🟦|📨)"
_ARROW = "➡\ufe0f?"

HEADER_PATTERNS = [
    # Полный заголовок.
    re.compile(
        rf"^{_MARK} (.+?) · "
        rf"(?:Telegram {_ARROW} ВК|ВК {_ARROW} Telegram)$"
    ),
    # Однострочный формат (текст может идти сразу после двоеточия).
    re.compile(rf"^{_MARK} (.+?) \((?:TG|ВК)\):(?: (.*))?$"),
    # Заголовок прошлых версий моста.
    re.compile(
        rf"^📨 Сообщение "
        rf"(?:Telegram {_ARROW} Вконтакте|ВКонтакте {_ARROW} Telegram)"
        rf" — (.+)$"
    ),
]


def parse_bridged(text):
    """
    Если текст — сообщение самого моста, возвращает
    (автор, чистый текст без заголовка и цитаты), иначе None.
    Нужна для сообщений, которых нет в памяти (после перезапуска).
    """
    if not text:
        return None

    first_line, _, rest = text.partition("\n")

    author = None
    inline_body = ""

    for pattern in HEADER_PATTERNS:
        match = pattern.match(first_line.strip())

        if match:
            groups = match.groups()
            author = groups[0].strip() or "неизвестный автор"

            if len(groups) > 1 and groups[1]:
                inline_body = groups[1]

            break

    if author is None:
        return None

    lines = rest.split("\n")
    index = 0

    while index < len(lines):
        line = lines[index]

        if not line.strip() or line.startswith(QUOTE_MARK):
            index += 1
        elif line.startswith("↪️ Ответ"):
            # Цитата в формате прошлых версий: две строки.
            index += 2
        else:
            break

    body = "\n".join(lines[index:]).strip()

    if inline_body:
        body = inline_body + ("\n" + body if body else "")

    return author, body


async def get_vk_user_name(user_id):
    """Получает имя пользователя или сообщества VK с кэшированием."""

    if user_id in user_names:
        user_names.move_to_end(user_id)
        return user_names[user_id]

    try:
        if user_id > 0:
            users = await vk_call(
                vk.users.get,
                user_ids=user_id,
            )

            if users:
                name = (
                    users[0].get("first_name", "")
                    + " "
                    + users[0].get("last_name", "")
                ).strip()
            else:
                name = f"пользователь {user_id}"

        else:
            response = await vk_call(
                vk.groups.getById,
                group_id=abs(user_id),
            )

            # В новых версиях API ответ — {"groups": [...]}.
            if isinstance(response, dict):
                groups = response.get("groups", [])
            else:
                groups = response

            if groups and groups[0].get("name"):
                name = groups[0]["name"]
            else:
                name = f"сообщество {abs(user_id)}"

    except Exception:
        logger.exception(
            "Не удалось получить имя VK %s",
            user_id,
        )
        name = (
            f"пользователь {user_id}"
            if user_id > 0
            else f"сообщество {abs(user_id)}"
        )

    user_names[user_id] = name
    _trim(user_names, MAX_CACHED_NAMES)
    return name


# =========================================================
# СБОРКА ТЕКСТА: ВК (format_data)
# =========================================================

class VkText:
    """Текст для ВК с отслеживанием смещений форматирования."""

    def __init__(self):
        self.text = ""
        self.items = []

    def add(self, text, style=None):
        if not text:
            return

        if style and VK_FORMATTING:
            self.items.append({
                "type": style,
                "offset": utf16_len(self.text),
                "length": utf16_len(text),
            })

        self.text += text


def build_vk_head(sender, show_header, quote, has_body):
    """
    Собирает заголовок и цитату для сообщения в ВК.
    quote — (автор, текст) или None.
    Возвращает (VkText, разделитель перед основным текстом).
    """
    sep = "\n" if INLINE_HEADER else "\n\n"
    merge = False

    head = VkText()

    if show_header:
        head.add(f"{SOURCE_MARK_TG} ")
        head.add(sender, "bold")
        head.add(" (TG):" if INLINE_HEADER else " · Telegram ➡️ ВК")

    if quote:
        quote_author, quote_text = quote

        if head.text:
            head.add(sep)

        quote_text = short(quote_text, QUOTE_LIMIT) or "сообщение без текста"

        head.add(
            f"{QUOTE_MARK} ↪️ {quote_author}\n{QUOTE_MARK} {quote_text}",
            "italic",
        )

    elif show_header and INLINE_HEADER and has_body:
        merge = True

    return head, (" " if merge else sep)


def make_vk_plan(sender, show_header, quote, body):
    """
    Возвращает (текст первого сообщения, format_data items,
    остальные части длинного текста).
    """
    head, sep = build_vk_head(sender, show_header, quote, bool(body))

    if head.text:
        room = VK_TEXT_LIMIT - len(head.text) - len(sep)
    else:
        room = VK_TEXT_LIMIT

    chunks = chunk_body(body, room, VK_TEXT_LIMIT)

    text = head.text

    if chunks:
        text = (text + sep + chunks[0]) if text else chunks[0]

    return text, head.items, chunks[1:]


# =========================================================
# СБОРКА ТЕКСТА: TELEGRAM (HTML)
# =========================================================

class TgText:
    """Текст для Telegram: обычная версия (для лимитов) и HTML."""

    def __init__(self):
        self.plain = ""
        self.html = ""

    def add(self, text, tag=None):
        if not text:
            return

        escaped = html.escape(text, quote=False)

        self.plain += text

        if tag:
            closing = tag.split()[0]
            self.html += f"<{tag}>{escaped}</{closing}>"
        else:
            self.html += escaped

    def add_raw(self, plain, html_str):
        self.plain += plain
        self.html += html_str


def build_tg_head(sender, show_header, quote, has_body):
    """
    Собирает заголовок и цитату для сообщения в Telegram.
    Возвращает (TgText, разделитель перед основным текстом).
    """
    sep = "\n" if INLINE_HEADER else "\n\n"
    merge = False

    head = TgText()

    if show_header:
        head.add(f"{SOURCE_MARK_VK} ")
        head.add(sender, "b")
        head.add(" (ВК):" if INLINE_HEADER else " · ВК ➡️ Telegram")

    if quote:
        quote_author, quote_text = quote

        if head.plain:
            head.add(sep)

        quote_text = (
            short(quote_text, TG_QUOTE_LIMIT) or "сообщение без текста"
        )

        if TG_NATIVE_QUOTE:
            inner = TgText()
            inner.add(quote_author, "b")
            inner.add("\n" + quote_text)

            head.add_raw(
                inner.plain,
                f"<blockquote expandable>{inner.html}</blockquote>",
            )
        else:
            head.add(
                f"{QUOTE_MARK} ↪️ {quote_author}\n"
                f"{QUOTE_MARK} {quote_text}"
            )

    elif show_header and INLINE_HEADER and has_body:
        merge = True

    return head, (" " if merge else sep)


def make_tg_parts(head, sep, body):
    """
    Возвращает список частей (plain, html) для отправки в Telegram.
    Первая часть содержит заголовок и цитату.
    """
    if head.plain:
        room = TG_TEXT_LIMIT - len(head.plain) - len(sep)
    else:
        room = TG_TEXT_LIMIT

    chunks = chunk_body(body, room, TG_TEXT_LIMIT)

    first_plain = head.plain
    first_html = head.html

    if chunks:
        escaped = html.escape(chunks[0], quote=False)

        if head.plain:
            first_plain += sep + chunks[0]
            first_html += sep + escaped
        else:
            first_plain = chunks[0]
            first_html = escaped

    parts = [(first_plain, first_html)]

    for chunk in chunks[1:]:
        parts.append((chunk, html.escape(chunk, quote=False)))

    return [part for part in parts if part[0]]


# =========================================================
# ОПРЕДЕЛЕНИЕ ЦЕЛИ ОТВЕТА
# =========================================================

def resolve_tg_reply(reply: Message):
    """
    Возвращает (автор, текст, Link или None) для сообщения,
    на которое ответили в Telegram.
    """
    link = links_by_tg.get(reply.message_id)

    if link:
        return link.author, link.text, link

    text = reply.text or reply.caption or ""

    bridged = parse_bridged(text)

    if bridged:
        return bridged[0], bridged[1], None

    author = (
        reply.from_user.full_name
        if reply.from_user
        else "неизвестный автор"
    )

    return author, text, None


async def resolve_vk_reply(reply):
    """
    Возвращает (автор, текст, Link или None) для сообщения,
    на которое ответили в ВК.
    """
    link = links_by_vk.get(reply.get("conversation_message_id"))

    if link:
        return link.author, link.text, link

    text = reply.get("text") or ""

    bridged = parse_bridged(text)

    if bridged:
        return bridged[0], bridged[1], None

    author = await get_vk_user_name(reply.get("from_id", 0))

    return author, text, None


# =========================================================
# TELEGRAM -> VK
# =========================================================

media_http_session = TimeoutSession()


def post_vk_photo_to_server(upload_url, data, index):
    """Отправляет одно фото полем `photo` и проверяет ответ upload-сервера."""
    response = media_http_session.post(
        upload_url,
        files={
            "photo": (
                f"telegram_photo_{index}.jpg",
                data,
                "image/jpeg",
            )
        },
        timeout=(HTTP_CONNECT_TIMEOUT, HTTP_READ_TIMEOUT),
    )

    try:
        response.raise_for_status()
        try:
            payload = response.json()
        except ValueError as exc:
            raise VkUploadError("upload-сервер VK вернул не JSON") from exc
    finally:
        response.close()

    if (
        not isinstance(payload, dict)
        or payload.get("error")
        or not payload.get("photo")
        or payload.get("server") is None
    ):
        raise VkUploadError(
            f"неполный ответ upload-сервера: {str(payload)[:200]}"
        )

    result = {
        "server": payload["server"],
        "photo": payload["photo"],
    }
    if payload.get("hash") is not None:
        result["hash"] = payload["hash"]

    return result


async def upload_one_vk_photo(photo_bytes, index):
    """Загружает и сохраняет одну фотографию по официальной схеме VK."""

    if not photo_bytes:
        raise VkUploadError("пустой файл фотографии")

    async def attempt():
        server_info = await vk_call(
            vk.photos.getMessagesUploadServer,
            peer_id=VK_PEER_ID,
        )
        upload_url = (
            server_info.get("upload_url")
            if isinstance(server_info, dict)
            else None
        )

        if not upload_url:
            raise VkUploadError("VK не вернул upload_url")

        save_params = await run_blocking(
            post_vk_photo_to_server,
            upload_url,
            photo_bytes,
            index,
        )

        saved = await vk_call(
            vk.photos.saveMessagesPhoto,
            **save_params,
        )

        if isinstance(saved, dict):
            saved = saved.get("response")

        if (
            not isinstance(saved, list)
            or not saved
            or not isinstance(saved[0], dict)
            or not saved[0].get("id")
            or saved[0].get("owner_id") is None
        ):
            raise VkUploadError("photos.saveMessagesPhoto не вернул фото")

        return saved[0]

    return await retry(attempt)


async def download_telegram_photo(photo):
    """Скачивает фотографию из Telegram и возвращает байты."""

    buffer = BytesIO()

    await retry(
        bot.download,
        photo,
        destination=buffer,
    )

    data = buffer.getvalue()
    if not data or len(data) > MAX_PHOTO_BYTES:
        raise VkUploadError(
            f"некорректный размер фото из Telegram: {len(data)} байт"
        )

    return data


async def send_vk_message(
    text="",
    attachment=None,
    items=None,
    reply_cmid=None,
):
    """
    Отправляет сообщение в VK с повторами.
    Возвращает conversation_message_id отправленного сообщения.
    """
    params = {
        "peer_ids": VK_PEER_ID,
        "random_id": secrets.randbits(31),
        "message": text,
    }

    if attachment:
        params["attachment"] = attachment

    if reply_cmid:
        params["forward"] = json.dumps({
            "peer_id": VK_PEER_ID,
            "conversation_message_ids": [reply_cmid],
            "is_reply": True,
        })

    if items and VK_FORMATTING:
        params["format_data"] = json.dumps({
            "version": "1",
            "items": items,
        })

    async def call(request_params):
        result = await vk_call(vk.messages.send, **request_params)

        item = result[0] if isinstance(result, list) and result else None

        # При peer_ids ошибка приходит внутри ответа.
        if item and item.get("error"):
            error = item["error"]
            raise VkSendError(
                error.get("code"),
                error.get("description"),
            )

        if not item:
            raise VkSendError(
                -1,
                "VK вернул пустой ответ messages.send",
            )

        return item.get("conversation_message_id") or item.get("message_id")

    try:
        return await retry(call, params)

    except (ApiError, VkSendError) as exc:
        if "format_data" not in params or exc.code in VK_RETRY_CODES:
            raise

        logger.warning(
            "VK не принял format_data, отправляю без форматирования"
        )

        params = dict(params)
        params.pop("format_data")
        params["random_id"] = secrets.randbits(31)

        return await retry(call, params)


TG_ATTACHMENT_NAMES = {
    "document": "документ",
    "video": "видео",
    "voice": "голосовое сообщение",
    "audio": "аудио",
    "video_note": "видеосообщение",
    "animation": "анимация",
    "sticker": "стикер",
}


def describe_unsupported_tg(message):
    """Кратко описывает вложения Telegram, которые мост не пересылает."""
    names = []
    for attr, label in TG_ATTACHMENT_NAMES.items():
        if getattr(message, attr, None):
            names.append(label)

    if not names:
        return None
    return "📎 Не пересылается: " + ", ".join(dict.fromkeys(names))


async def send_telegram_to_vk(messages):
    """Отправляет текст и фото из Telegram в VK. Ошибки передаёт воркеру."""
    first = messages[0]

    sender = (
        first.from_user.full_name
        if first.from_user
        else "Пользователь Telegram"
    )

    author_key = first.from_user.id if first.from_user else None

    # Подпись у альбома Telegram находится у одной из фотографий.
    body = next(
        (
            m.text or m.caption
            for m in messages
            if m.text or m.caption
        ),
        "",
    )

    all_photos = [
        m.photo[-1]
        for m in messages
        if m.photo
    ]
    photos = all_photos[:MAX_PHOTOS]
    failed_photos = max(0, len(all_photos) - len(photos))

    unsupported = next(
        (
            note
            for note in (describe_unsupported_tg(m) for m in messages)
            if note
        ),
        None,
    )

    # Фотографии. Одно неудачное фото не отменяет остальные фото и текст.
    attachments = []

    if photos:
        downloaded = await asyncio.gather(
            *[download_telegram_photo(p) for p in photos],
            return_exceptions=True,
        )

        for index, data in enumerate(downloaded):
            if isinstance(data, BaseException):
                failed_photos += 1
                logger.warning(
                    "Не удалось скачать фото Telegram: %s",
                    safe_error_text(data) if isinstance(data, Exception) else data,
                )
                continue

            try:
                item = await upload_one_vk_photo(data, index)
                attachment = f"photo{item['owner_id']}_{item['id']}"

                if item.get("access_key"):
                    attachment += f"_{item['access_key']}"

                attachments.append(attachment)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failed_photos += 1
                logger.warning(
                    "Не удалось загрузить фото в VK (%s/%s): %s: %s",
                    failed_photos,
                    len(photos),
                    type(exc).__name__,
                    safe_error_text(exc),
                )

    attachment_str = ",".join(attachments) or None

    extra_lines = []
    if unsupported:
        extra_lines.append(unsupported)
    if failed_photos:
        extra_lines.append(
            f"⚠️ Не удалось переслать фотографий: {failed_photos}"
        )

    full_body = "\n".join(filter(None, [body, *extra_lines]))

    if not full_body and not attachment_str:
        raise RuntimeError("Нечего отправлять в VK")

    # Цель ответа.
    reply = first.reply_to_message
    reply_info = resolve_tg_reply(reply) if reply else None

    native_link = None

    if NATIVE_REPLIES and reply_info:
        link = reply_info[2]

        if link and link.vk_cmid:
            native_link = link

    # Заголовок автора.
    needed = header_needed("tg2vk", author_key)

    show_header = (
        not HEADER_ONLY_ON_CHANGE
        or needed
        or bool(reply)
        or bool(extra_lines)
    )

    def plan(native):
        quote = None

        if reply_info and not native:
            quote = (reply_info[0], reply_info[1])

        return make_vk_plan(sender, show_header, quote, full_body)

    # Первое сообщение: нативный ответ, при ошибке параметра ответа — цитата.
    # На сетевые ошибки здесь fallback не делаем, чтобы не продублировать
    # уже отправленное на сервере сообщение с новым random_id.
    native = native_link is not None
    text, items, extra = plan(native)

    try:
        cmid = await send_vk_message(
            text,
            attachment=attachment_str,
            items=items,
            reply_cmid=native_link.vk_cmid if native else None,
        )

    except (ApiError, VkSendError):
        if not native:
            raise

        logger.warning(
            "Нативный ответ в VK не принят, использую текстовую цитату"
        )

        text, items, extra = plan(False)

        cmid = await send_vk_message(
            text,
            attachment=attachment_str,
            items=items,
        )

    # Остальные части длинного текста.
    for part in extra:
        await send_vk_message(part)

    # Запоминаем соответствие для будущих ответов.
    if cmid is not None:
        link = Link(
            tg_id=first.message_id,
            vk_cmid=cmid,
            author=sender,
            text=(body or full_body)[:500],
        )

        remember_link(
            link,
            [m.message_id for m in messages],
        )

    logger.info(
        "Telegram -> VK: отправлено (фото: %s, ошибок фото: %s)",
        len(attachments),
        failed_photos,
    )


async def notify_tg_delivery_failure(message):
    """Сообщает в исходный чат Telegram об окончательной неудаче доставки."""
    notice = (
        f"{FAILURE_NOTICE_PREFIX} не удалось переслать сообщение в VK "
        "после нескольких попыток. Попробуйте отправить его ещё раз."
    )

    try:
        await retry(
            bot.send_message,
            chat_id=TG_CHAT_ID,
            text=notice,
            reply_parameters=ReplyParameters(
                message_id=message.message_id,
                allow_sending_without_reply=True,
            ),
        )
    except Exception as exc:
        logger.error(
            "Не удалось отправить уведомление в Telegram: %s: %s",
            type(exc).__name__,
            safe_error_text(exc),
        )


async def telegram_to_vk_worker():
    """Последовательно отправляет сообщения из очереди в VK."""
    while True:
        messages = await tg_queue.get()

        try:
            await send_telegram_to_vk(messages)

        except asyncio.CancelledError:
            raise

        except Exception as exc:
            logger.exception(
                "Окончательная ошибка Telegram -> VK (%s)",
                type(exc).__name__,
            )
            await notify_tg_delivery_failure(messages[0])

        finally:
            tg_queue.task_done()


async def flush_album(group_id):
    """Через паузу после последнего фото отправляет альбом в очередь."""

    await asyncio.sleep(ALBUM_WAIT)

    messages = album_buffers.pop(group_id, [])
    album_tasks.pop(group_id, None)

    if messages:
        messages.sort(key=lambda m: m.message_id)
        await tg_queue.put(messages)


@dp.message()
async def telegram_handler(message: Message):
    """Обработчик сообщений Telegram."""

    if message.chat.id != TG_CHAT_ID:
        return

    # Не пересылаем сообщения ботов (в том числе свои уведомления о сбоях).
    if message.from_user and message.from_user.is_bot:
        return

    # Любое сообщение пользователя Telegram прерывает ленту
    # сообщений из ВК: следующему из них снова нужен заголовок.
    header_state["vk2tg"] = None

    unsupported = describe_unsupported_tg(message)

    # Поддерживаем текст, фотографии и пояснение о неподдержанных вложениях.
    if not (
        message.text
        or message.caption
        or message.photo
        or unsupported
    ):
        return

    # Альбом: собираем все фотографии с одним media_group_id.
    if message.media_group_id and message.photo:
        group_id = message.media_group_id

        album_buffers[group_id].append(message)

        old_task = album_tasks.get(group_id)

        if old_task:
            old_task.cancel()

        album_tasks[group_id] = asyncio.create_task(
            flush_album(group_id)
        )

        return

    await tg_queue.put([message])


# =========================================================
# ПОЛУЧЕНИЕ ФОТОГРАФИЙ ИЗ VK
# =========================================================

def get_vk_photo_url(photo):
    """Выбирает фотографию максимального доступного размера."""

    sizes = photo.get("sizes", [])

    if sizes:
        best = max(
            sizes,
            key=lambda item: (
                item.get("width", 0)
                * item.get("height", 0)
            ),
        )

        if best.get("url"):
            return best["url"]

    # Совместимость со старым форматом фотографий.
    for key in (
        "photo_2560",
        "photo_1280",
        "photo_807",
        "photo_604",
        "photo_130",
        "photo_75",
    ):
        if photo.get(key):
            return photo[key]

    return None


def get_vk_photo_urls(attachments):
    """Извлекает URL всех фотографий из вложений VK."""

    result = []

    for attachment in attachments or []:
        if attachment.get("type") != "photo":
            continue

        photo = attachment.get("photo", {})
        url = get_vk_photo_url(photo)

        if url:
            result.append(url)

    return result


def download_vk_photo(url):
    """Скачивает фотографию из VK потоково и с ограничением размера."""
    # Отдельная сессия на поток: фото скачиваются параллельно.
    with TimeoutSession() as session:
        response = session.get(
            url,
            stream=True,
            timeout=(HTTP_CONNECT_TIMEOUT, HTTP_READ_TIMEOUT),
        )

        try:
            response.raise_for_status()

            length = response.headers.get("Content-Length")
            if length and int(length) > MAX_PHOTO_BYTES:
                raise ValueError(f"фотография слишком большая: {length} байт")

            chunks = []
            size = 0

            for chunk in response.iter_content(chunk_size=64 * 1024):
                if not chunk:
                    continue
                size += len(chunk)
                if size > MAX_PHOTO_BYTES:
                    raise ValueError("фотография превышает допустимый размер")
                chunks.append(chunk)

            data = b"".join(chunks)
            if not data:
                raise ValueError("пустой ответ при скачивании фотографии")

            return data
        finally:
            response.close()


ATTACHMENT_NAMES = {
    "sticker": "стикер",
    "video": "видео",
    "doc": "документ",
    "audio": "аудио",
    "audio_message": "голосовое сообщение",
    "link": "ссылка",
    "wall": "запись со стены",
    "market": "товар",
    "poll": "опрос",
    "graffiti": "граффити",
    "gift": "подарок",
}


def describe_unsupported(message):
    """Перечисляет вложения VK, которые мост не пересылает."""

    names = []

    for attachment in message.get("attachments") or []:
        kind = attachment.get("type")

        if kind == "photo":
            continue

        names.append(ATTACHMENT_NAMES.get(kind, kind or "вложение"))

    fwd_count = len(message.get("fwd_messages") or [])

    if fwd_count:
        names.append(f"пересланных сообщений: {fwd_count}")

    if not names:
        return None

    return "📎 Не пересылается: " + ", ".join(names)


# =========================================================
# ОТПРАВКА VK -> TELEGRAM
# =========================================================

async def send_tg_text(html_text, reply_params=None):
    """Отправляет текстовое сообщение в Telegram."""

    return await retry(
        bot.send_message,
        chat_id=TG_CHAT_ID,
        text=html_text,
        parse_mode=ParseMode.HTML,
        reply_parameters=reply_params,
    )


async def send_vk_to_telegram(message):
    """Пересылает текст и фотографии из VK в Telegram."""

    try:
        body = (message.get("text") or "").strip()

        all_photo_urls = get_vk_photo_urls(
            message.get("attachments")
        )
        photo_urls = all_photo_urls[:MAX_PHOTOS]
        skipped_photos = len(all_photo_urls) - len(photo_urls)

        unsupported = describe_unsupported(message)

        # Пустое сообщение (например, служебное) не пересылаем.
        if not body and not photo_urls and not unsupported:
            return

        # Скачиваем фотографии.
        photo_files = await asyncio.gather(
            *[
                retry(
                    run_blocking,
                    download_vk_photo,
                    url,
                )
                for url in photo_urls
            ],
            return_exceptions=True,
        )

        # Не прерываем отправку из-за одной неудачной фотографии.
        valid_photos = []

        for photo in photo_files:
            if isinstance(photo, Exception):
                logger.warning(
                    "Не удалось скачать фотографию VK: %s",
                    safe_error_text(photo),
                )
            elif isinstance(photo, BaseException):
                raise photo
            else:
                valid_photos.append(photo)

        extra_lines = []

        if unsupported:
            extra_lines.append(unsupported)

        if skipped_photos:
            extra_lines.append(
                f"⚠️ Пропущено фотографий (лимит {MAX_PHOTOS}): {skipped_photos}"
            )

        failed = len(photo_urls) - len(valid_photos)

        if failed:
            extra_lines.append(
                f"⚠️ Не удалось скачать фотографий: {failed}"
            )

        sender_id = int(message.get("from_id", 0))
        sender_name = await get_vk_user_name(sender_id)

        # Цель ответа.
        reply = message.get("reply_message")
        reply_info = await resolve_vk_reply(reply) if reply else None

        reply_params = None

        if NATIVE_REPLIES and reply_info:
            link = reply_info[2]

            if link and link.tg_id:
                reply_params = ReplyParameters(
                    message_id=link.tg_id,
                    allow_sending_without_reply=True,
                )

        quote = None

        if reply_info and reply_params is None:
            quote = (reply_info[0], reply_info[1])

        # Заголовок автора.
        needed = header_needed("vk2tg", sender_id)

        show_header = (
            not HEADER_ONLY_ON_CHANGE
            or needed
            or bool(reply)
            or bool(extra_lines)
        )

        full_body = "\n".join(filter(None, [body, *extra_lines]))

        head, sep = build_tg_head(
            sender_name,
            show_header,
            quote,
            bool(full_body),
        )

        parts = make_tg_parts(head, sep, full_body)

        sent = []

        # Только текст
        if not valid_photos:
            for index, (_, html_text) in enumerate(parts):
                sent.append(
                    await send_tg_text(
                        html_text,
                        reply_params if index == 0 else None,
                    )
                )

            logger.info("VK -> Telegram: текст отправлен")

        # Фотографии
        else:
            caption = None

            # Короткий текст идёт подписью к первой фотографии,
            # длинный — отдельными сообщениями перед фотографиями.
            if parts:
                first_plain, first_html = parts[0]

                if len(parts) == 1 and len(first_plain) <= TG_CAPTION_LIMIT:
                    caption = first_html
                else:
                    for index, (_, html_text) in enumerate(parts):
                        sent.append(
                            await send_tg_text(
                                html_text,
                                reply_params if index == 0 else None,
                            )
                        )

                    reply_params = None

            failed_send_count = 0

            for start in range(0, len(valid_photos), 10):

                chunk = valid_photos[start:start + 10]

                media = []

                for index, photo_bytes in enumerate(chunk):

                    photo_file = BufferedInputFile(
                        photo_bytes,
                        filename=f"vk_photo_{start + index}.jpg",
                    )

                    media.append(
                        InputMediaPhoto(
                            media=photo_file,
                            caption=(
                                caption
                                if start == 0 and index == 0
                                else None
                            ),
                            parse_mode=ParseMode.HTML,
                        )
                    )

                try:
                    if len(media) == 1:
                        result = await retry(
                            bot.send_photo,
                            chat_id=TG_CHAT_ID,
                            photo=media[0].media,
                            caption=media[0].caption,
                            parse_mode=ParseMode.HTML,
                            reply_parameters=reply_params,
                        )

                        sent.append(result)

                    else:
                        result = await retry(
                            bot.send_media_group,
                            chat_id=TG_CHAT_ID,
                            media=media,
                            reply_parameters=reply_params,
                        )

                        sent.extend(result)

                except asyncio.CancelledError:
                    raise

                except Exception as exc:
                    failed_send_count += len(chunk)
                    logger.warning(
                        "Не удалось отправить фото в Telegram: %s: %s",
                        type(exc).__name__,
                        safe_error_text(exc),
                    )

                reply_params = None

            if failed_send_count:
                note = (
                    "⚠️ Мост: не удалось отправить в Telegram "
                    f"фотографий: {failed_send_count}"
                )
                sent.append(await send_tg_text(html.escape(note)))

            logger.info(
                "VK -> Telegram: отправлено фотографий: %s, ошибок: %s",
                len(valid_photos) - failed_send_count,
                failed_send_count,
            )

        # Запоминаем соответствие для будущих ответов.
        vk_cmid = message.get("conversation_message_id")

        if sent and vk_cmid is not None:
            link = Link(
                tg_id=sent[0].message_id,
                vk_cmid=vk_cmid,
                author=sender_name,
                text=body[:500],
            )

            remember_link(
                link,
                [item.message_id for item in sent],
            )

    except asyncio.CancelledError:
        raise

    except Exception as exc:
        logger.error(
            "Ошибка отправки сообщения VK -> Telegram: %s: %s",
            type(exc).__name__,
            safe_error_text(exc),
        )
        raise


async def notify_vk_delivery_failure(vk_cmid=None):
    """Сообщает в исходную беседу VK об окончательной неудаче доставки."""
    notice = (
        f"{FAILURE_NOTICE_PREFIX} не удалось переслать сообщение в Telegram "
        "после нескольких попыток. Попробуйте отправить его ещё раз."
    )

    try:
        await send_vk_message(notice, reply_cmid=vk_cmid)
    except Exception as exc:
        logger.error(
            "Не удалось отправить уведомление в VK: %s: %s",
            type(exc).__name__,
            safe_error_text(exc),
        )


async def vk_to_telegram_worker():
    """Последовательно пересылает очередь сообщений VK в Telegram."""
    while True:
        message = await vk_queue.get()

        try:
            await send_vk_to_telegram(message)

        except asyncio.CancelledError:
            raise

        except Exception:
            logger.exception("Окончательная ошибка VK -> Telegram")
            await notify_vk_delivery_failure(
                message.get("conversation_message_id")
            )

        finally:
            vk_queue.task_done()


# =========================================================
# ОБРАБОТКА СОБЫТИЙ VK
# =========================================================

def extract_vk_message(event):
    """Извлекает сообщение из события Long Poll."""

    obj = event.object

    if isinstance(obj, dict):
        message = obj.get("message", obj)
    else:
        message = getattr(obj, "message", None)

    if isinstance(message, dict):
        return message

    return None


async def handle_vk_event(event):
    """Проверяет новое сообщение VK и ставит его в очередь пересылки."""

    if event.type != VkBotEventType.MESSAGE_NEW:
        return

    message = extract_vk_message(event)

    if not message:
        return

    # Получаем отправителя.
    sender_id = int(message.get("from_id", 0))

    # Отсекаем сообщения сообществ и собственные сообщения/уведомления бота.
    # Сообщения обычных пользователей VK имеют положительный ID.
    if sender_id <= 0:
        return

    # Получаем ID беседы.
    peer_id = int(message.get("peer_id", 0))

    if peer_id != VK_PEER_ID:
        return

    # Любое сообщение пользователя ВК прерывает ленту
    # сообщений из Telegram: следующему из них снова нужен заголовок.
    header_state["tg2vk"] = None

    await vk_queue.put(message)


# =========================================================
# VK LONG POLL
# =========================================================

async def ensure_longpoll_client():
    """Создаёт Long Poll в фоне, не задерживая запуск polling Telegram."""

    async def attempt():
        return await asyncio.wait_for(
            run_blocking(init_longpoll_client),
            timeout=VK_INIT_TIMEOUT,
        )

    return await retry(attempt)


async def vk_listener():
    """Получает VK Long Poll и быстро ставит события в ограниченную очередь."""
    logger.info("Задача VK Long Poll запущена")
    failures = 0

    while True:
        try:
            if vk_longpoll is None:
                logger.info("Инициализация VK Long Poll…")
                await ensure_longpoll_client()
                logger.info("VK Long Poll инициализирован")

            events = await run_blocking(vk_longpoll.check)
            failures = 0

            for event in events:
                try:
                    await handle_vk_event(event)

                except asyncio.CancelledError:
                    raise

                except Exception:
                    logger.exception("Ошибка постановки события VK в очередь")

        except asyncio.CancelledError:
            logger.info("VK Long Poll остановлен")
            raise

        except Exception as exc:
            failures += 1
            delay = min(3 * (2 ** min(failures - 1, 4)), 30)

            logger.warning(
                "Ошибка VK Long Poll (%s: %s). Повтор через %s с",
                type(exc).__name__,
                safe_error_text(exc),
                delay,
            )

            await asyncio.sleep(delay)


# =========================================================
# ЗАПУСК
# =========================================================

async def cancel_task(task):
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


async def main():
    logger.info("Запуск Telegram <-> VK моста")
    init_api_clients()

    vk_task = asyncio.create_task(vk_listener())
    tg_worker_task = asyncio.create_task(telegram_to_vk_worker())
    vk_worker_task = asyncio.create_task(vk_to_telegram_worker())

    try:
        # Polling Telegram стартует сразу и не ждёт инициализацию VK Long Poll.
        await dp.start_polling(bot)

    finally:
        logger.info("Остановка моста: обработка уже принятых сообщений…")

        for task in list(album_tasks.values()):
            task.cancel()
        album_tasks.clear()
        album_buffers.clear()

        # Сначала останавливаем производителя VK, затем даём воркерам
        # ограниченное время доотправить уже принятые сообщения.
        await cancel_task(vk_task)

        try:
            await asyncio.wait_for(
                asyncio.gather(tg_queue.join(), vk_queue.join()),
                timeout=SHUTDOWN_DRAIN_TIMEOUT,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "Очереди не успели опустеть перед остановкой: "
                "TG -> VK=%s, VK -> TG=%s",
                tg_queue.qsize(),
                vk_queue.qsize(),
            )

        for task in (tg_worker_task, vk_worker_task):
            await cancel_task(task)

        close_http_clients()

        if bot is not None:
            await bot.session.close()

        logger.info("Мост остановлен")


if __name__ == "__main__":
    try:
        asyncio.run(main())

    except KeyboardInterrupt:
        logger.info("Программа остановлена пользователем")