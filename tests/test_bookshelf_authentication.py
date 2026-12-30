import asyncio
import os
import json
import sys
import unittest
from unittest.mock import AsyncMock, patch

import httpx

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'Scripts')))

import bookshelfAPI


class TestBookshelfAuthentication(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []
        self.response_status = 200
        self.response_payload = {'fixture': True}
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

    def receive(self, request):
        self.requests.append(request)
        return httpx.Response(self.response_status, json=self.response_payload)

    def new_client(self, *args, **kwargs):
        kwargs['transport'] = self.transport
        return self.client_type(*args, **kwargs)

    async def test_invalid_scoped_token_never_uses_the_default_credential(self):
        for token in (None, 7, b'bytes-token'):
            with self.subTest(token=token):
                with self.assertRaises(TypeError):
                    with bookshelfAPI.bookshelf_token_context(token):
                        await bookshelfAPI.bookshelf_conn('/libraries', GET=True)
        self.assertEqual(self.requests, [])
        await bookshelfAPI.bookshelf_conn('/libraries', GET=True)
        self.assertEqual(self.requests[-1].headers['Authorization'],
                         'Bearer fixture-token-not-a-secret')

    async def test_invalid_nested_token_preserves_the_selected_credential(self):
        with bookshelfAPI.bookshelf_token_context('outer-synthetic'):
            with self.assertRaises(TypeError):
                with bookshelfAPI.bookshelf_token_context(None):
                    await bookshelfAPI.bookshelf_conn('/libraries', GET=True)
            self.assertEqual(self.requests, [])
            await bookshelfAPI.bookshelf_conn('/libraries', GET=True)
        self.assertEqual(self.requests[-1].headers['Authorization'],
                         'Bearer outer-synthetic')

    async def test_empty_scoped_token_does_not_use_the_default_credential(self):
        with bookshelfAPI.bookshelf_token_context(''):
            await bookshelfAPI.bookshelf_conn('/libraries', GET=True)
        self.assertNotIn('Authorization', self.requests[-1].headers)

    async def test_nested_token_scope_restores_credentials_after_exception(self):
        with bookshelfAPI.bookshelf_token_context('outer-synthetic'):
            await bookshelfAPI.bookshelf_conn('/libraries', GET=True)
            with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                with bookshelfAPI.bookshelf_token_context('inner-synthetic'):
                    await bookshelfAPI.bookshelf_conn('/libraries', GET=True)
                    raise RuntimeError('interrupted')
            await bookshelfAPI.bookshelf_conn('/libraries', GET=True)
        await bookshelfAPI.bookshelf_conn('/libraries', GET=True)
        self.assertEqual([r.headers.get('Authorization') for r in self.requests], [
            'Bearer outer-synthetic', 'Bearer inner-synthetic',
            'Bearer outer-synthetic', 'Bearer fixture-token-not-a-secret',
        ])

    async def test_cancelled_token_scope_restores_default_in_the_same_task(self):
        entered = asyncio.Event()

        async def selected_request():
            try:
                with bookshelfAPI.bookshelf_token_context('cancelled-synthetic'):
                    await bookshelfAPI.bookshelf_conn('/libraries', GET=True)
                    entered.set()
                    await asyncio.Event().wait()
            except asyncio.CancelledError:
                await bookshelfAPI.bookshelf_conn('/libraries', GET=True)
                raise

        pending = asyncio.create_task(selected_request())
        try:
            await asyncio.wait_for(entered.wait(), 2)
        finally:
            pending.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await pending
        self.assertEqual([r.headers.get('Authorization') for r in self.requests], [
            'Bearer cancelled-synthetic', 'Bearer fixture-token-not-a-secret',
        ])

    async def test_cover_requests_only_authorize_the_abs_origin(self):
        self.response_status = 404
        for origin, expected in (
            ("", "http://fixture.invalid/api/items/book-id/cover"),
            ("http://fixture.invalid:8181", "http://fixture.invalid:8181/api/items/book-id/cover"),
            ("https://covers.invalid/books/", "https://covers.invalid/books/api/items/book-id/cover"),
        ):
            with self.subTest(origin=origin), patch.object(bookshelfAPI, "optional_image_url", origin):
                self.requests.clear()
                self.assertIsNone(await bookshelfAPI.bookshelf_cover_bytes("book-id"))
                request, = self.requests
                self.assertEqual(str(request.url), expected)
                if origin:
                    self.assertNotIn("Authorization", request.headers)
                else:
                    self.assertEqual(request.headers["Authorization"], "Bearer fixture-token-not-a-secret")

    async def test_bearer_authentication_does_not_appear_in_url(self):
        response = await bookshelfAPI.bookshelf_conn('libraries', GET=True, params='limit=2')
        self.assertEqual(response.status_code, 200)
        request = self.requests[-1]
        self.assertEqual(request.headers['Authorization'], 'Bearer fixture-token-not-a-secret')
        self.assertEqual(request.url.path, '/api/libraries')
        self.assertEqual(dict(request.url.params), {'limit': '2'})

    async def test_explicit_authorization_is_preserved_without_url_token(self):
        await bookshelfAPI.bookshelf_conn('/libraries', GET=True,
                                         Headers={'Authorization': 'Bearer caller-fixture-token'})
        request = self.requests[-1]
        self.assertEqual(request.headers['Authorization'], 'Bearer caller-fixture-token')
        self.assertNotIn('token', request.url.params)

    async def test_unauthenticated_request_omits_environment_credentials(self):
        await bookshelfAPI.bookshelf_conn('/libraries', GET=True, Token=False)
        request = self.requests[-1]
        self.assertNotIn('Authorization', request.headers)
        self.assertNotIn('token', request.url.params)

    async def test_parameter_prefixes_have_identical_query_values(self):
        for params in ['limit=2', '?limit=2', '&limit=2']:
            with self.subTest(params=params):
                await bookshelfAPI.bookshelf_conn('/libraries', GET=True, params=params)
                self.assertEqual(dict(self.requests[-1].url.params), {'limit': '2'})

    async def test_post_preserves_payload_without_url_token(self):
        payload = {'currentTime': 12.5}
        await bookshelfAPI.bookshelf_conn('/session/fixture/sync', POST=True, Data=payload)
        request = self.requests[-1]
        self.assertEqual(request.method, 'POST')
        self.assertEqual(json.loads(request.content), payload)
        self.assertEqual(request.headers['Authorization'], 'Bearer fixture-token-not-a-secret')
        self.assertNotIn('token', request.url.params)

    async def test_not_found_warning_does_not_expose_token(self):
        self.response_status = 404
        for method in ['GET', 'POST', 'PATCH']:
            with self.subTest(method=method):
                with self.assertLogs(bookshelfAPI.logger, level='WARNING') as messages:
                    response = await bookshelfAPI.bookshelf_conn('/missing-fixture', **{method: True})
                self.assertEqual(response.status_code, 404)
                warning = '\n'.join(messages.output)
                self.assertIn('/missing-fixture', warning)
                self.assertNotIn('fixture-token-not-a-secret', warning)
                self.assertNotIn('token=', warning)

    async def test_progress_updates_authenticate_books_and_podcast_episodes(self):
        for media_type in ['book', 'podcast']:
            for finished in [True, False]:
                with self.subTest(media_type=media_type, finished=finished):
                    self.response_payload = {
                        'mediaType': media_type,
                        'media': {'audioFiles': [{'duration': 60}]},
                    }
                    episodes = [{'id': 'fixture-episode', 'audioFile': {'duration': 60}}]
                    with patch.object(bookshelfAPI, 'bookshelf_get_podcast_episodes',
                                      new=AsyncMock(return_value=episodes)):
                        episode = 'fixture-episode' if media_type == 'podcast' else None
                        if finished:
                            result = await bookshelfAPI.bookshelf_mark_book_finished(
                                'fixture-book', 'fixture-session', episode)
                        else:
                            result = await bookshelfAPI.bookshelf_mark_book_unfinished(
                                'fixture-book', episode)
                    self.assertTrue(result)
                    request = self.requests[-1]
                    expected_path = '/api/me/progress/fixture-book'
                    if episode:
                        expected_path += '/' + episode
                    self.assertEqual(request.method, 'PATCH')
                    self.assertEqual(request.url.path, expected_path)
                    self.assertEqual(request.headers['Authorization'], 'Bearer fixture-token-not-a-secret')
                    self.assertNotIn('token', request.url.params)
                    payload = json.loads(request.content)
                    self.assertIs(payload['isFinished'], finished)
                    self.assertEqual(payload['progress'], 1.0 if finished else 0.0)
                    self.assertEqual(payload['currentTime'], 60.0 if finished else 0.0)
                    self.assertEqual('finishedAt' in payload, finished)

    async def test_token_login_uses_selected_token_in_header(self):
        captured = []

        def receive(request, **kwargs):
            captured.append(request)
            response = bookshelfAPI.requests.Response()
            response.status_code = 200
            response._content = json.dumps({'user': {
                'token': 'selected-user-token', 'username': 'fixture-user', 'type': 'user',
            }}).encode()
            return response

        with patch.object(bookshelfAPI.requests.Session, 'send', side_effect=receive):
            user = bookshelfAPI.bookshelf_user_login(token='selected-user-token')
        self.assertEqual(user['username'], 'fixture-user')
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0].url, 'http://fixture.invalid/api/authorize')
        self.assertEqual(captured[0].headers['Authorization'], 'Bearer selected-user-token')


if __name__ == '__main__':
    unittest.main()
