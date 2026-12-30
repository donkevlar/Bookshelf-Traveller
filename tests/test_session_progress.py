import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'Scripts'))
import bookshelfAPI


class TestSessionProgress(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []
        self.client_type = httpx.AsyncClient
        self.transport = httpx.MockTransport(self.receive)
        environment = patch.dict(os.environ, {
            'bookshelfURL': 'http://fixture.invalid',
            'bookshelfToken': 'fixture-token-not-a-secret',
            'bookshelfCAFile': '',
            'BOOKSHELF_CA_FILE': '',
        })
        environment.start()
        self.addCleanup(environment.stop)
        clients = patch.object(bookshelfAPI.httpx, 'AsyncClient', self.new_client)
        clients.start()
        self.addCleanup(clients.stop)

    def new_client(self, *args, **kwargs):
        kwargs['transport'] = self.transport
        return self.client_type(*args, **kwargs)

    def receive(self, request):
        self.requests.append(request)
        if request.method == 'GET' and request.url.path.startswith('/api/session/'):
            data = {'libraryItemId': 'session-item', 'duration': 60, 'currentTime': 10}
        elif request.method == 'GET' and request.url.path.startswith('/api/items/'):
            data = {'mediaType': 'book', 'media': {'audioFiles': [{'duration': 60}]}}
        else:
            data = {}
        return httpx.Response(200, json=data)

    async def assert_wrong_item_is_not_updated(self, **kwargs):
        result = await bookshelfAPI.bookshelf_session_update(
            'fixture-session', 'different-item', 5, **kwargs)
        mutations = [r for r in self.requests if r.method in ['POST', 'PATCH', 'PUT', 'DELETE']]
        self.assertEqual(mutations, [], 'Wrong-item session must not mutate progress or completion')
        self.assertFalse(result[3])

    async def test_wrong_item_normal_update_is_rejected(self):
        await self.assert_wrong_item_is_not_updated(next_time=25)

    async def test_wrong_item_overflow_is_rejected(self):
        await self.assert_wrong_item_is_not_updated(next_time=100)

    async def test_wrong_item_finish_is_rejected(self):
        await self.assert_wrong_item_is_not_updated(mark_finished=True)

    async def test_same_item_update_preserves_requested_position(self):
        result = await bookshelfAPI.bookshelf_session_update(
            'fixture-session', 'session-item', 5, next_time=25)
        self.assertEqual(result, (25, 60, 10, False))
        updates = [r for r in self.requests if r.method == 'POST']
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0].url.path, '/api/session/fixture-session/sync')
        self.assertEqual(json.loads(updates[0].content)['currentTime'], 25)

    async def test_same_item_overflow_clamps_to_duration(self):
        result = await bookshelfAPI.bookshelf_session_update(
            'fixture-session', 'session-item', 5, next_time=100)
        self.assertEqual(result, (60, 60, 10, True))
        updates = [r for r in self.requests if r.method == 'POST']
        self.assertEqual(len(updates), 1)
        self.assertEqual(json.loads(updates[0].content)['currentTime'], 60)

    async def test_same_item_finish_updates_completion(self):
        result = await bookshelfAPI.bookshelf_session_update(
            'fixture-session', 'session-item', 5, mark_finished=True)
        self.assertEqual(result, (60, 60, 10, True))
        completions = [r for r in self.requests if r.method == 'PATCH']
        self.assertEqual(len(completions), 1)
        self.assertEqual(completions[0].url.path, '/api/me/progress/session-item')
        self.assertTrue(json.loads(completions[0].content)['isFinished'])


if __name__ == '__main__':
    unittest.main()
