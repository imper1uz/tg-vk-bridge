
import asyncio
import logging
import os
import secrets
from collections import defaultdict
from io import BytesIO

import requests
import vk_api

from aiogram import Bot, Dispatcher
from aiogram.types import (
    Message,
    BufferedInputFile,
    InputMediaPhoto,
)
from dotenv import load_dotenv
from vk_api.bot_longpoll import VkBotLongPoll, VkBotEventType


# =========================================================
# НАСТРОЙКИ
# =========================================================

load_dotenv()

TG_BOT_TOKEN = os.getenv("TG_BOT_TOKEN")
TG_CHAT_ID = int(os.getenv("TG_CHAT_ID", "0"))

VK_TOKEN = os.getenv("VK_TOKEN")
VK_GROUP_ID = int(os.getenv("VK_GROUP_ID", "0"))
VK_CHAT_ID = int(os.getenv("VK_CHAT_ID", "0"))

VK_API_VERSION = "5.199"

if not all([
    TG_BOT_TOKEN,
    VK_TOKEN,
    TG_CHAT_ID,
    VK_GROUP_ID,
    VK_CHAT_ID,
]):
    raise RuntimeError(
        "Проверьте настройки TG_BOT_TOKEN, TG_CHAT_ID, "
        "VK_TOKEN, VK_GROUP_ID и VK_CHAT_ID в файле .env"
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

bot = Bot(token=TG_BOT_TOKEN)
dp = Dispatcher()

vk_session = vk_api.VkApi(
    token=VK_TOKEN,
    api_version=VK_API_VERSION,
)

vk = vk_session.get_api()
vk_upload = vk_api.VkUpload(vk_session)

vk_longpoll = VkBotLongPoll(
    vk_session,
    VK_GROUP_ID,
)

# Не допускаем одновременного обращения к VK API
# из нескольких обработчиков.
vk_lock = asyncio.Lock()

# Кэш имён пользователей VK.
user_names = {}


# =========================================================
# ОБЩИЕ ФУНКЦИИ
# =========================================================

async def vk_call(function, *args, **kwargs):
    """
    Выполняет синхронный вызов VK API в отдельном потоке.
    Запросы к VK API выполняются последовательно.
    """
    async with vk_lock:
        return await asyncio.to_thread(
            function,
            *args,
            **kwargs,
        )


def split_text(text, limit=4000):
    """Разбивает длинный текст на части."""
    if not text:
        return []

    return [
        text[i:i + limit]
        for i in range(0, len(text), limit)
    ]


async def get_vk_user_name(user_id):
    """Получает имя пользователя VK с кэшированием."""

    if user_id in user_names:
        return user_names[user_id]

    if user_id <= 0:
        return f"сообщество {abs(user_id)}"

    try:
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

    except Exception:
        logger.exception(
            "Не удалось получить имя пользователя VK %s",
            user_id,
        )
        name = f"пользователь {user_id}"

    user_names[user_id] = name
    return name


# =========================================================
# ЦИТИРОВАНИЕ TELEGRAM -> VK
# =========================================================

def make_telegram_text(message: Message):
    """Формирует текст для отправки из Telegram в VK."""

    sender = (
        message.from_user.full_name
        if message.from_user
        else "Пользователь Telegram"
    )

    parts = [
        f"📨 Telegram — {sender}"
    ]

    if message.reply_to_message:
        reply = message.reply_to_message

        reply_sender = (
            reply.from_user.full_name
            if reply.from_user
            else "неизвестный автор"
        )

        reply_text = (
            reply.text
            or reply.caption
            or "сообщение без текста"
        )

        parts.append(
            f"↪️ Ответ на сообщение {reply_sender}:\n"
            f"{reply_text}"
        )

    text = message.text or message.caption

    if text:
        parts.append(text)

    return "\n\n".join(parts)


# =========================================================
# TELEGRAM -> VK
# =========================================================

async def send_telegram_to_vk(message: Message):
    """Отправляет текст или фотографию из Telegram в VK."""

    text = make_telegram_text(message)

    try:
        # Фотография
        if message.photo:

            photo = message.photo[-1]

            telegram_file = await bot.get_file(
                photo.file_id
            )

            photo_buffer = BytesIO()

            await bot.download_file(
                telegram_file.file_path,
                destination=photo_buffer,
            )

            photo_buffer.seek(0)
            photo_buffer.name = "telegram_photo.jpg"

            # Загружаем фотографию в VK.
            uploaded = await vk_call(
                vk_upload.photo_messages,
                photo_buffer,
                peer_id=VK_CHAT_ID,
            )

            attachments = ",".join(
                f"photo{item['owner_id']}_{item['id']}"
                + (
                    f"_{item['access_key']}"
                    if item.get("access_key")
                    else ""
                )
                for item in uploaded
            )

            # Отправляем текст и фотографию.
            await vk_call(
                vk.messages.send,
                peer_id=VK_CHAT_ID,
                random_id=secrets.randbits(31),
                message=text,
                attachment=attachments,
            )

            logger.info(
                "Telegram -> VK: фотография отправлена"
            )

        # Только текст
        elif text:

            for part in split_text(text, 4000):
                await vk_call(
                    vk.messages.send,
                    peer_id=VK_CHAT_ID,
                    random_id=secrets.randbits(31),
                    message=part,
                )

            logger.info(
                "Telegram -> VK: текст отправлен"
            )

    except Exception:
        logger.exception(
            "Ошибка отправки сообщения Telegram -> VK"
        )


@dp.message()
async def telegram_handler(message: Message):
    """Обработчик сообщений Telegram."""

    if message.chat.id != TG_CHAT_ID:
        return

    # Не пересылаем сообщения ботов.
    if message.from_user and message.from_user.is_bot:
        return

    # Поддерживаем только текст и фотографии.
    if not message.text and not message.caption and not message.photo:
        return

    await send_telegram_to_vk(message)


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
    """Скачивает фотографию из VK."""

    response = requests.get(
        url,
        timeout=25,
    )

    response.raise_for_status()

    return response.content


# =========================================================
# ЦИТИРОВАНИЕ VK -> TELEGRAM
# =========================================================

async def make_vk_text(message):
    """Формирует текст сообщения VK для Telegram."""

    sender_id = message.get("from_id", 0)

    sender_name = await get_vk_user_name(sender_id)

    parts = [
        f"📨 ВКонтакте — {sender_name}"
    ]

    reply = message.get("reply_message")

    if reply:
        reply_sender_id = reply.get("from_id", 0)

        reply_sender = await get_vk_user_name(
            reply_sender_id
        )

        reply_text = (
            reply.get("text")
            or reply.get("caption")
            or "сообщение без текста"
        )

        parts.append(
            f"↪️ Ответ на сообщение {reply_sender}:\n"
            f"{reply_text}"
        )

    text = message.get("text", "")

    if text:
        parts.append(text)

    return "\n\n".join(parts)


# =========================================================
# ОТПРАВКА VK -> TELEGRAM
# =========================================================

async def send_vk_to_telegram(message):
    """Пересылает текст и фотографии из VK в Telegram."""

    try:
        text = await make_vk_text(message)

        attachments = message.get("attachments", [])

        photo_urls = get_vk_photo_urls(attachments)

        # Скачиваем фотографии.
        photo_files = await asyncio.gather(
            *[
                asyncio.to_thread(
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
                    photo,
                )
            else:
                valid_photos.append(photo)

        # Если фотографий нет — отправляем текст.
        if not valid_photos:

            if text:
                for part in split_text(text, 4000):
                    await bot.send_message(
                        chat_id=TG_CHAT_ID,
                        text=part,
                    )

            logger.info(
                "VK -> Telegram: текст отправлен"
            )

            return

        # Telegram разрешает caption до 1024 символов.
        caption = text if len(text) <= 1024 else None

        # Если текст длиннее лимита caption,
        # сначала отправляем его отдельными сообщениями.
        if text and caption is None:
            for part in split_text(text, 4000):
                await bot.send_message(
                    chat_id=TG_CHAT_ID,
                    text=part,
                )

        # Отправляем фотографии группами максимум по 10.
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
                    )
                )

            if len(media) == 1:
                await bot.send_photo(
                    chat_id=TG_CHAT_ID,
                    photo=media[0].media,
                    caption=media[0].caption,
                )
            else:
                await bot.send_media_group(
                    chat_id=TG_CHAT_ID,
                    media=media,
                )

        logger.info(
            "VK -> Telegram: отправлено фотографий: %s",
            len(valid_photos),
        )

    except Exception:
        logger.exception(
            "Ошибка отправки сообщения VK -> Telegram"
        )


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
    """Обрабатывает новое сообщение VK."""

    if event.type != VkBotEventType.MESSAGE_NEW:
        return

    message = extract_vk_message(event)

    if not message:
        return

    # Получаем отправителя.
    sender_id = int(message.get("from_id", 0))

    # Отсекаем сообщения сообществ и собственные сообщения бота.
    # Сообщения обычных пользователей VK имеют положительный ID.
    if sender_id <= 0:
        return

    # Получаем ID беседы.
    peer_id = int(message.get("peer_id", 0))

    if peer_id != VK_CHAT_ID:
        return

    await send_vk_to_telegram(message)


# =========================================================
# VK LONG POLL
# =========================================================

async def vk_listener():
    """
    Постоянно получает события VK.
    Синхронное ожидание Long Poll выполняется не в основном
    потоке asyncio.
    """

    logger.info("VK Long Poll запущен")

    while True:
        try:
            events = await asyncio.to_thread(
                vk_longpoll.check
            )

            for event in events:
                try:
                    await handle_vk_event(event)

                except Exception:
                    logger.exception(
                        "Ошибка обработки события VK"
                    )

        except asyncio.CancelledError:
            logger.info("VK Long Poll остановлен")
            raise

        except Exception:
            logger.exception(
                "Ошибка VK Long Poll. Повтор через 3 секунды."
            )

            await asyncio.sleep(3)


# =========================================================
# ЗАПУСК
# =========================================================

async def main():

    logger.info("Запуск Telegram <-> VK моста")

    vk_task = asyncio.create_task(
        vk_listener()
    )

    try:
        await dp.start_polling(bot)

    finally:
        vk_task.cancel()

        try:
            await vk_task
        except asyncio.CancelledError:
            pass

        await bot.session.close()

        logger.info("Мост остановлен")


if __name__ == "__main__":
    try:
        asyncio.run(main())

    except KeyboardInterrupt:
        logger.info("Программа остановлена пользователем")
