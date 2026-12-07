"""Optional real-service checks.

BOOKSHELF_TEST_FIXTURE names a JSON file containing url, username, password,
library_id, library_name and item_id for an isolated Audiobookshelf fixture. Discovery
skips these checks without that file; direct execution requires it.
"""
import asyncio
import importlib
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch


class TestAudiobookshelfService(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture_path = os.environ.get('BOOKSHELF_TEST_FIXTURE')
        if not fixture_path:
            raise unittest.SkipTest('No isolated Audiobookshelf fixture selected')
        cls.fixture = json.loads(Path(fixture_path).read_text())
        for field in ['url', 'username', 'password', 'library_id', 'library_name', 'item_id']:
            if not isinstance(cls.fixture.get(field), str) or not cls.fixture[field]:
                raise ValueError(f'Missing fixture field: {field}')
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'Scripts'))
        cls.api = importlib.import_module('bookshelfAPI')

    def setUp(self):
        environment = patch.dict(os.environ, {
            'bookshelfURL': self.fixture['url'],
            'bookshelfToken': '',
            'bookshelfCAFile': '',
            'BOOKSHELF_CA_FILE': '',
        })
        environment.start()
        self.addCleanup(environment.stop)

    def test_invalid_password_is_rejected(self):
        user = self.api.bookshelf_user_login(
            self.fixture['username'], self.fixture['password'] + '-invalid')
        self.assertEqual(user['token'], '')
        self.assertEqual(user['username'], '')

    def test_authenticated_client_sees_selected_library(self):
        user = self.api.bookshelf_user_login(
            self.fixture['username'], self.fixture['password'])
        self.assertEqual(user['username'], self.fixture['username'])
        self.assertTrue(user['token'])
        authorized = self.api.bookshelf_user_login(token=user['token'])
        self.assertEqual(authorized['username'], user['username'])
        with patch.dict(os.environ, {'bookshelfToken': user['token']}):
            libraries = asyncio.run(self.api.bookshelf_libraries())
        self.assertIn(self.fixture['library_name'], libraries)
        self.assertEqual(libraries[self.fixture['library_name']][0], self.fixture['library_id'])

    def test_invalid_bearer_token_is_rejected(self):
        with patch.dict(os.environ, {'bookshelfToken': 'invalid-fixture-token'}):
            response = asyncio.run(self.api.bookshelf_conn('/libraries', GET=True))
        self.assertIn(response.status_code, [401, 403])

    def test_book_completion_and_reset_persist_on_server(self):
        user = self.api.bookshelf_user_login(
            self.fixture['username'], self.fixture['password'])
        self.assertTrue(user['token'])
        item_id = self.fixture['item_id']

        async def check_progress():
            self.assertTrue(await self.api.bookshelf_mark_book_finished(item_id, ''))
            response = await self.api.bookshelf_conn('/me/progress/' + item_id, GET=True)
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.json()['isFinished'])
            self.assertTrue(await self.api.bookshelf_mark_book_unfinished(item_id))
            response = await self.api.bookshelf_conn('/me/progress/' + item_id, GET=True)
            self.assertEqual(response.status_code, 200)
            progress = response.json()
            self.assertFalse(progress['isFinished'])
            self.assertEqual(progress['currentTime'], 0)

        with patch.dict(os.environ, {'bookshelfToken': user['token']}):
            asyncio.run(check_progress())


if __name__ == '__main__':
    if not os.environ.get('BOOKSHELF_TEST_FIXTURE'):
        raise SystemExit('BOOKSHELF_TEST_FIXTURE is required for direct execution')
    unittest.main()
