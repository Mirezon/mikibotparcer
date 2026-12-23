import json
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import v


class BotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        database = patch.object(v, "DB_NAME", str(Path(tmp.name) / "test.db"))
        database.start()
        self.addCleanup(database.stop)
        v.init_db()
        self.game = v.GameInfo("Игра", version="1.0")
        self.sid = v.save_new(1, "steam", "730", self.game, "original")

    def test_owner_only(self):
        self.assertFalse(v.delete_sub(self.sid, 2))
        self.assertTrue(v.delete_sub(self.sid, 1))
        self.assertFalse(v.delete_sub(self.sid, 1))

    def test_stale_check_cannot_overwrite_replacement(self):
        row = v.get_subscription(self.sid)
        v.delete_sub(self.sid, 1)
        v.save_new(2, "steam", "123", v.GameInfo("Другая"), "new")
        self.assertFalse(v.update_sub(row, self.game, "late"))
        self.assertEqual(v.subscriptions()[0][2], "Другая")

    def test_shared_chat(self):
        v.register_user(1, -3)
        v.register_user(2, -3)
        self.assertEqual(v.user_chats(), [-3])

    async def test_missing_version_then_update(self):
        with patch.object(v, "info_for", side_effect=[
            (v.GameInfo("Игра"), "missing"),
            (v.GameInfo("Игра", version="1.1"), "new"),
        ]):
            self.assertFalse((await v.inspect(v.get_subscription(self.sid), None))[0])
            self.assertEqual(await v.inspect(v.get_subscription(self.sid), None), (True, "1.0", "1.1"))

    async def test_steam_news(self):
        details = {"730": {"success": True, "data": {"pc_requirements": []}}}
        news = {"appnews": {"newsitems": [{"title": "Patch v2.4"}, {"title": "v1.1"}]}}
        with patch.object(v, "get_url", side_effect=[json.dumps(details), json.dumps(news)]):
            info, _ = await v.steam(None, "730")
        self.assertEqual(info.version, "2.4")

    async def test_pagination(self):
        search = "игра" * 10
        query = AsyncMock()
        rows = [(i, 1, search) for i in range(6)]
        with patch.object(v, "subscriptions", return_value=rows):
            await v.show_list(query, 1, search=search)
        buttons = query.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
        data = buttons[5][0].callback_data
        self.assertLessEqual(len(data.encode()), 64)
        self.assertEqual(v.searches[data.split(":")[2]], search)

    async def test_summary_batches(self):
        changes = [(i, "Игра", "1", "2", v.now()) for i in range(21)]
        with patch.object(v, "broadcast_summary") as send:
            await v.send_changes(None, changes)
        self.assertEqual([len(c.args[2].inline_keyboard) for c in send.await_args_list], [10, 10, 1])

    async def test_timeout(self):
        session = Mock()
        session.get.side_effect = TimeoutError
        self.assertIsNone(await v.get_url(session, "https://example.org"))

    async def test_connector_blocks_localhost(self):
        with patch.object(v, "public_socket", wraps=v.public_socket) as factory:
            async with v.source_session() as session:
                self.assertIsNone(await v.get_url(session, "http://127.0.0.1/"))
            factory.assert_called()

    def test_address_filter(self):
        for host in ("127.0.0.1", "10.1.1.1", "169.254.169.254", "::1", "::ffff:192.168.1.1", "ff02::1"):
            with self.subTest(host=host), self.assertRaises(OSError):
                v.public_socket((socket.AF_INET, socket.SOCK_STREAM, 0, "", (host, 80)))

    def test_build_app_without_polling(self):
        with patch.object(v, "BOT_TOKEN", "123:test"), patch.object(v.Application, "run_polling") as run:
            v.main()
        run.assert_called_once()

    async def test_response_limit(self):
        async def chunks(size):
            for _ in range(81):
                yield b"x" * size

        response = Mock(status=200)
        response.content.iter_chunked.side_effect = chunks
        session = Mock()
        session.get.return_value = AsyncMock()
        session.get.return_value.__aenter__.return_value = response
        self.assertIsNone(await v.get_url(session, "https://example.org"))
