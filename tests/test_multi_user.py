import unittest
import contextlib
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
import sqlite3
import os
import shutil
import tempfile
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'Scripts')))

import multi_user


class TestMultiUserDatabase(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.test_dir, 'test_user_info.db')

        # Override multi_user DB connection
        self.orig_conn = multi_user.conn
        self.orig_cursor = multi_user.cursor

        multi_user.conn = sqlite3.connect(self.db_path)
        multi_user.cursor = multi_user.conn.cursor()
        multi_user.table_create()

    def tearDown(self):
        multi_user.conn.close()
        multi_user.conn = self.orig_conn
        multi_user.cursor = self.orig_cursor
        if os.path.exists(self.test_dir):
            shutil.rmtree(self.test_dir)

    def test_user_insertion_and_search(self):
        success = multi_user.insert_data(user="alice", token="tok_123", discord_id=1001)
        self.assertTrue(success)

        # Duplicate insert should return False
        dup_success = multi_user.insert_data(user="alice", token="tok_123", discord_id=1001)
        self.assertFalse(dup_success)

        # Search by discord ID
        results = multi_user.search_user_db(discord_id=1001)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0], ("tok_123", "alice"))

        # Search by token
        user_res = multi_user.search_user_db(token="tok_123")
        self.assertEqual(user_res, ("alice",))

        # Search by username
        tok_res = multi_user.search_user_db(user="alice")
        self.assertEqual(tok_res, ("tok_123",))

    def test_user_deletion(self):
        multi_user.insert_data(user="bob", token="tok_456", discord_id=1002)
        del_success = multi_user.remove_user_db(user="bob")
        self.assertTrue(del_success)

        # Search after deletion
        results = multi_user.search_user_db(discord_id=1002)
        self.assertEqual(len(results), 0)


class TestRepeatedLogin(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        TestMultiUserDatabase.setUp(self)

    def tearDown(self):
        TestMultiUserDatabase.tearDown(self)

    async def repeat_login(self):
        stored_token = 'stored-synthetic-secret'
        multi_user.insert_data(user='listener', token=stored_token, discord_id=1001)
        modal = SimpleNamespace(
            responses={'modal_username': 'listener', 'modal_password': 'synthetic-password'},
            send=AsyncMock())
        bot = SimpleNamespace(wait_for_modal=AsyncMock(return_value=modal),
                              load_extension=Mock(), unload_extension=Mock())
        ctx = SimpleNamespace(voice_state=None, author=SimpleNamespace(id=1001), bot=bot,
                              send_modal=AsyncMock(), send=AsyncMock())
        extension = object.__new__(multi_user.MultiUser)
        stdout = io.StringIO()
        with patch.dict(os.environ, {'bookshelfToken': 'previous-synthetic-credential'}), \
             patch.object(multi_user.c, 'bookshelf_user_login', return_value={
                 'token': 'fresh-synthetic-token', 'username': 'listener', 'type': 'user'}), \
             contextlib.redirect_stdout(stdout):
            await multi_user.MultiUser.user_login.callback(extension, ctx)
            selected = os.environ.get('bookshelfToken')
        return stored_token, selected, stdout.getvalue(), modal, bot

    async def test_repeat_login_selects_the_stored_row_credential(self):
        stored, selected, _, modal, bot = await self.repeat_login()
        self.assertEqual(selected, stored)
        modal.send.assert_awaited_once_with(content='Successfully logged in as listener.', ephemeral=True)
        bot.unload_extension.assert_called_once_with('administration')
        bot.load_extension.assert_not_called()

    async def test_repeat_login_does_not_print_the_stored_token(self):
        stored, _, stdout, _, _ = await self.repeat_login()
        self.assertNotIn(stored, stdout)


if __name__ == "__main__":
    unittest.main()
