import asyncio
import sys
import io
import os

from dotenv import load_dotenv

from aiogram import Bot, Dispatcher, types
import vk_api
from vk_api.utils import get_random_id

# Загружаем переменные из .env файла
load_dotenv()

# ==================== НАСТРОЙКИ СВЯЗИ ====================
TG_BOT_TOKEN = os.getenv("TG_BOT_TOKEN")
TG_CHAT_ID = int(os.getenv("TG_CHAT_ID", 0))

VK_TOKEN = os.getenv("VK_TOKEN")
VK_CHAT_ID = int(os.getenv("VK_CHAT_ID", 0))
# =========================================================

# Проверка наличия ключевых переменных
if not TG_BOT_TOKEN or not VK_TOKEN or not TG_CHAT_ID or not VK_CHAT_ID:
    print("[Ошибка] Не все переменные окружения найдены в .env файле!")
    sys.exit(1)

# Инициализируем бота Telegram
bot = Bot(token=TG_BOT_TOKEN)
dp = Dispatcher()

# Инициализируем сессию ВКонтакте
try:
    vk_session = vk_api.VkApi(token=VK_TOKEN)
    vk = vk_session.get_api()
except Exception as e:
    print(f"[Ошибка] Не удалось авторизовать токен ВК: {e}")
    sys.exit(1)


def send_to_vk(text: str, photo_bytes: bytes = None):
    """Синхронная функция отправки текста и опционального фото в ВК"""
    try:
        attachments = []
        
        # Если переданы байты фотографии, загружаем её на сервер ВК
        if photo_bytes:
            upload = vk_api.VkUpload(vk_session)
            # Превращаем байты в файлоподобный объект
            photo_file = io.BytesIO(photo_bytes)
            photo_file.name = 'photo.jpg'
            
            # Загружаем фото в сообщения сообщества
            photo_data = upload.photo_messages(photo_file, peer_id=VK_CHAT_ID)[0]
            # Формируем строку attachment (photoOWNER_ID_PHOTO_ID)
            attachments.append(f"photo{photo_data['owner_id']}_{photo_data['id']}")

        # Отправляем сообщение (с вложением или без)
        vk.messages.send(
            peer_id=VK_CHAT_ID,
            message=text,
            attachment=",".join(attachments) if attachments else None,
            random_id=get_random_id()
        )
        print("[Успех -> VK] Переслано сообщение с медиа" if photo_bytes else "[Успех -> VK] Переслано сообщение")
    except Exception as e:
        print(f"[Ошибка -> VK] Не удалось отправить сообщение: {e}")

@dp.message()
async def handle_tg_message(message: types.Message):
    # Проверяем, что ID чата совпадает
    if message.chat.id != TG_CHAT_ID:
        return

    # Игнорируем сообщения, если в них нет ни текста, ни фотографии
    if not message.text and not message.photo:
        return

    # Собираем имя автора текущего сообщения
    author_name = message.from_user.full_name or "Пользователь"

    # --- БЛОК ОБРАБОТКИ ЦИТАТЫ (REPLY) ---
    reply_text = ""
    if message.reply_to_message:
        reply_author = "Пользователь"
        if message.reply_to_message.from_user:
            reply_author = message.reply_to_message.from_user.full_name
            
        reply_original_text = message.reply_to_message.text or "[Медиавложение/Изображение]"

        if len(reply_original_text) > 60:
            reply_original_text = reply_original_text[:57] + "..."

        reply_text = f"┌ В ответ {reply_author}:\n│ «{reply_original_text}»\n"
    # -------------------------------------

    # Извлекаем текст сообщения (если это фото, текст лежит в поле caption)
    main_text = message.text or message.caption or ""

    # Собираем финальный вид текста для ВК
    vk_text = f"{reply_text}[Telegram] {author_name}"
    if main_text:
        vk_text += f":\n{main_text}"

    # --- БЛОК СКАЧИВАНИЯ ФОТОГРАФИИ ---
    photo_bytes = None
    if message.photo:
        try:
            # message.photo - это массив разных размеров. [-1] берет самое лучшее качество
            photo = message.photo[-1]
            # Скачиваем файл из Telegram в объект BytesIO
            photo_file = await bot.download(photo.file_id)
            # Получаем чистые байты
            photo_bytes = photo_file.read()
        except Exception as e:
            print(f"[Ошибка -> TG] Не удалось скачать фото: {e}")
    # ----------------------------------

    # Отправляем в ВК в фоновом потоке, передавая текст и байты фото (если оно есть)
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, send_to_vk, vk_text, photo_bytes)

async def main():
    print("=" * 50)
    print("Мост синхронизации TG -> VK успешно запущен!")
    print("Слушаю чат Telegram...")
    print("=" * 50)
    
    await dp.start_polling(bot)

if __name__ == '__main__':
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nПрограмма остановлена.")
