"""Юнит-тесты моста. Сетевые вызовы и реальные токены не используются."""

import asyncio
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

TEST_ENV = {
    "TG_BOT_TOKEN": "123456789:AAFakeTokenForUnitTestsOnly_1234567890",
    "TG_CHAT_ID": "-1001234567890",
    "VK_TOKEN": "fake-vk-token-for-unit-tests",
    "VK_GROUP_ID": "123456",
    "VK_CHAT_ID": "2000000007",
}

for key, value in TEST_ENV.items():
    os.environ[key] = value

import main  # noqa: E402


def make_tg_message(message_id=10, text="Привет", is_bot=False, photos=None):
    return SimpleNamespace(
        message_id=message_id,
        chat=SimpleNamespace(id=main.TG_CHAT_ID),
        from_user=SimpleNamespace(
            id=777,
            full_name="Иван Тест",
            is_bot=is_bot,
        ),
        text=text,
        caption=None,
        photo=photos,
        media_group_id=None,
        reply_to_message=None,
        document=None,
        video=None,
        voice=None,
        audio=None,
        video_note=None,
        animation=None,
        sticker=None,
    )


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.old_bot = main.bot
        self.old_vk = main.vk
        self.old_tg_queue = main.tg_queue
        self.old_vk_queue = main.vk_queue

        main.bot = None
        main.vk = SimpleNamespace(
            photos=SimpleNamespace(
                getMessagesUploadServer=Mock(
                    return_value={"upload_url": "https://upload.example/put"}
                ),
                saveMessagesPhoto=Mock(
                    return_value=[{
                        "owner_id": -123456,
                        "id": 456,
                        "access_key": "abc",
                    }]
                ),
            ),
            messages=SimpleNamespace(send=Mock()),
        )
        main.tg_queue = asyncio.Queue(maxsize=20)
        main.vk_queue = asyncio.Queue(maxsize=20)
        main.links_by_tg.clear()
        main.links_by_vk.clear()
        main.header_state["tg2vk"] = None
        main.header_state["vk2tg"] = None

    async def asyncTearDown(self):
        main.bot = self.old_bot
        main.vk = self.old_vk
        main.tg_queue = self.old_tg_queue
        main.vk_queue = self.old_vk_queue
        main.close_http_clients()

    def test_import_has_no_network_clients(self):
        env = os.environ.copy()
        env.update(TEST_ENV)
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import main; assert main.bot is None; "
                "assert main.vk_longpoll is None",
            ],
            cwd=main.BASE_DIR,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    async def test_photo_upload_uses_photo_field(self):
        response = Mock()
        response.json.return_value = {
            "server": 11,
            "photo": "encoded-photo",
            "hash": "hash123",
        }
        response.raise_for_status.return_value = None

        with patch.object(
            main.media_http_session, "post", return_value=response
        ) as post:
            params = main.post_vk_photo_to_server(
                "https://upload.example/put", b"jpeg-bytes", 0
            )

        self.assertEqual(
            params,
            {"server": 11, "photo": "encoded-photo", "hash": "hash123"},
        )
        files = post.call_args.kwargs["files"]
        self.assertEqual(list(files), ["photo"])
        self.assertEqual(files["photo"][1], b"jpeg-bytes")
        response.close.assert_called_once()

    async def test_photo_upload_rejects_missing_photo_in_response(self):
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"error": "temporary failure"}

        with patch.object(
            main.media_http_session, "post", return_value=response
        ):
            with self.assertRaises(main.VkUploadError):
                main.post_vk_photo_to_server(
                    "https://upload.example/put", b"jpeg", 0
                )
        response.close.assert_called_once()

    async def test_single_photo_upload_retries_bad_response(self):
        calls = 0

        def post_side_effect(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise main.VkUploadError("photo is undefined")
            return {"server": 1, "photo": "ok", "hash": "h"}

        with (
            patch.object(
                main, "post_vk_photo_to_server", side_effect=post_side_effect
            ),
            patch("asyncio.sleep", new=AsyncMock()),
        ):
            item = await main.upload_one_vk_photo(b"jpeg", 0)

        self.assertEqual(calls, 2)
        self.assertEqual(item["id"], 456)
        self.assertEqual(
            main.vk.photos.getMessagesUploadServer.call_count, 2
        )

    async def test_failed_photo_does_not_drop_text(self):
        msg = make_tg_message(
            text="Важный текст",
            photos=[SimpleNamespace(file_id="p1")],
        )

        with (
            patch.object(
                main,
                "download_telegram_photo",
                new=AsyncMock(return_value=b"jpeg"),
            ),
            patch.object(
                main,
                "upload_one_vk_photo",
                new=AsyncMock(side_effect=main.VkUploadError("bad photo")),
            ),
            patch.object(
                main, "send_vk_message", new=AsyncMock(return_value=555)
            ) as send_vk,
        ):
            await main.send_telegram_to_vk([msg])

        send_vk.assert_awaited_once()
        sent_text = send_vk.call_args.args[0]
        self.assertIn("Важный текст", sent_text)
        self.assertIn("Не удалось переслать фотографий: 1", sent_text)
        self.assertIsNone(send_vk.call_args.kwargs["attachment"])
        self.assertEqual(main.links_by_tg[10].vk_cmid, 555)

    async def test_successful_photo_is_attached(self):
        msg = make_tg_message(
            text="Подпись",
            photos=[SimpleNamespace(file_id="p1")],
        )

        with (
            patch.object(
                main,
                "download_telegram_photo",
                new=AsyncMock(return_value=b"jpeg"),
            ),
            patch.object(
                main,
                "upload_one_vk_photo",
                new=AsyncMock(return_value={
                    "owner_id": -123456,
                    "id": 456,
                    "access_key": "abc",
                }),
            ),
            patch.object(
                main, "send_vk_message", new=AsyncMock(return_value=556)
            ) as send_vk,
        ):
            await main.send_telegram_to_vk([msg])

        self.assertEqual(
            send_vk.call_args.kwargs["attachment"],
            "photo-123456_456_abc",
        )

    async def test_tg_worker_notifies_source_chat_and_never_loops(self):
        msg = make_tg_message(message_id=77, text="Тест сбоя")
        main.bot = SimpleNamespace(
            send_message=AsyncMock(
                return_value=SimpleNamespace(message_id=999)
            )
        )

        with patch.object(
            main,
            "send_telegram_to_vk",
            new=AsyncMock(side_effect=RuntimeError("vk unavailable")),
        ):
            worker = asyncio.create_task(main.telegram_to_vk_worker())
            await main.tg_queue.put([msg])
            await asyncio.wait_for(main.tg_queue.join(), timeout=2)
            await main.cancel_task(worker)

        main.bot.send_message.assert_awaited_once()
        notice_text = main.bot.send_message.call_args.kwargs["text"]
        self.assertTrue(notice_text.startswith(main.FAILURE_NOTICE_PREFIX))
        self.assertEqual(
            main.bot.send_message.call_args.kwargs[
                "reply_parameters"
            ].message_id,
            77,
        )

        # Уведомление отправлено ботом: обработчик обязан его проигнорировать.
        bot_notice = make_tg_message(
            message_id=999, text=notice_text, is_bot=True
        )
        await main.telegram_handler(bot_notice)
        self.assertEqual(main.tg_queue.qsize(), 0)

    async def test_vk_worker_notifies_source_chat_and_ignores_group_echo(self):
        with (
            patch.object(
                main,
                "send_vk_to_telegram",
                new=AsyncMock(side_effect=RuntimeError("tg unavailable")),
            ),
            patch.object(
                main, "send_vk_message", new=AsyncMock(return_value=888)
            ) as send_vk,
        ):
            worker = asyncio.create_task(main.vk_to_telegram_worker())
            await main.vk_queue.put({
                "conversation_message_id": 42,
                "from_id": 555,
                "peer_id": main.VK_PEER_ID,
                "text": "сообщение",
            })
            await asyncio.wait_for(main.vk_queue.join(), timeout=2)
            await main.cancel_task(worker)

        send_vk.assert_awaited_once()
        self.assertTrue(
            send_vk.call_args.args[0].startswith(main.FAILURE_NOTICE_PREFIX)
        )
        self.assertEqual(send_vk.call_args.kwargs["reply_cmid"], 42)

        # Сообщение от имени сообщества (from_id < 0) не пересылается обратно.
        echo = SimpleNamespace(
            type=main.VkBotEventType.MESSAGE_NEW,
            object={
                "message": {
                    "from_id": -main.VK_GROUP_ID,
                    "peer_id": main.VK_PEER_ID,
                    "text": send_vk.call_args.args[0],
                    "conversation_message_id": 43,
                }
            },
        )
        await main.handle_vk_event(echo)
        self.assertEqual(main.vk_queue.qsize(), 0)

        # Сообщение из чужой беседы тоже отбрасывается.
        foreign = SimpleNamespace(
            type=main.VkBotEventType.MESSAGE_NEW,
            object={
                "message": {
                    "from_id": 555,
                    "peer_id": main.VK_PEER_ID + 999,
                    "text": "чужой чат",
                }
            },
        )
        await main.handle_vk_event(foreign)
        self.assertEqual(main.vk_queue.qsize(), 0)

    async def test_vk_random_id_stable_across_retries(self):
        main.vk = SimpleNamespace(messages=SimpleNamespace(send=Mock()))
        fake_call = AsyncMock(side_effect=[
            main.VkSendError(6, "Too many requests"),
            [{"conversation_message_id": 321}],
        ])

        with (
            patch.object(main, "vk_call", new=fake_call),
            patch("asyncio.sleep", new=AsyncMock()),
        ):
            cmid = await main.send_vk_message("hello")

        self.assertEqual(cmid, 321)
        self.assertEqual(fake_call.await_count, 2)
        first_id = fake_call.call_args_list[0].kwargs["random_id"]
        second_id = fake_call.call_args_list[1].kwargs["random_id"]
        self.assertEqual(first_id, second_id)

    async def test_format_data_fallback_not_used_for_rate_limit(self):
        main.vk = SimpleNamespace(messages=SimpleNamespace(send=Mock()))
        fake_call = AsyncMock(return_value=[{"conversation_message_id": 1}])

        with (
            patch.object(main, "vk_call", new=fake_call),
            patch("asyncio.sleep", new=AsyncMock()),
        ):
            fake_call.side_effect = [
                main.VkSendError(100, "bad format_data"),
                [{"conversation_message_id": 88}],
            ]
            cmid = await main.send_vk_message(
                "hi", items=[{"type": "bold", "offset": 0, "length": 2}]
            )
            self.assertEqual(cmid, 88)
            self.assertNotIn("format_data", fake_call.call_args.kwargs)

            fake_call.reset_mock()
            fake_call.side_effect = main.VkSendError(6, "flood")
            with self.assertRaises(main.VkSendError):
                await main.send_vk_message(
                    "hi", items=[{"type": "bold", "offset": 0, "length": 2}]
                )
            # Только 3 исходные попытки retry, без повторов «без форматирования».
            self.assertEqual(fake_call.await_count, main.RETRY_ATTEMPTS)

    async def test_run_blocking_cancellation_is_immediate(self):
        task = asyncio.create_task(main.run_blocking(time.sleep, 0.6))
        await asyncio.sleep(0.03)
        started = time.monotonic()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.2)

    def test_safe_error_text_hides_longpoll_key_and_token(self):
        text = main.safe_error_text(
            Exception("https://lp.vk.com/x?key=SECRET&ts=1 access_token=TOK")
        )
        self.assertNotIn("SECRET", text)
        self.assertNotIn("TOK", text)
        self.assertIn("<hidden>", text)

    def test_telegram_server_error_is_retryable(self):
        from aiogram.exceptions import TelegramServerError

        exc = TelegramServerError(method=None, message="Bad Gateway")
        self.assertIsNotNone(main.retry_delay(exc, 1))


if __name__ == "__main__":
    unittest.main(verbosity=2)
