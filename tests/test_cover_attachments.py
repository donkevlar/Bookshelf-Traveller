"""Protected artwork through the real HTTP client and native Discord upload."""
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import discord
import httpx
import socket

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'Scripts'))
import bookshelfAPI
from ui_components import cover_attachments, cover_files, page_covers

PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j8mQAAAAASUVORK5CYII=')
TOKEN = 'synthetic-cover-credential'


class CoverHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.observed.append((self.path, self.headers.get('Authorization')))
        accepted = self.headers.get('Authorization') == 'Bearer ' + TOKEN
        if getattr(self.server, 'disconnect', False):
            self.connection.shutdown(socket.SHUT_RDWR)
            self.connection.close()
            return
        status = getattr(self.server, 'cover_status', 200) if accepted else 403
        self.send_response(status)
        self.send_header('Content-Type', getattr(self.server, 'cover_type', 'image/png') if accepted else 'text/plain')
        body = getattr(self.server, 'cover_body', PNG) if accepted else b'Forbidden'
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class CoverAttachments(unittest.IsolatedAsyncioTestCase):
    def attachment(self, filename, attachment_id=1):
        return discord.Attachment(data={
            'id': str(attachment_id), 'filename': filename, 'size': len(PNG),
            'url': 'https://cdn.invalid/image', 'proxy_url': 'https://proxy.invalid/image',
        }, state=SimpleNamespace(http=None))

    def setUp(self):
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), CoverHandler)
        self.server.observed = []
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.origin = f'http://127.0.0.1:{self.server.server_port}'
        environment = patch.dict(os.environ, {
            'bookshelfURL': self.origin, 'bookshelfToken': TOKEN,
            'bookshelfCAFile': '', 'BOOKSHELF_CA_FILE': '',
        })
        environment.start()
        self.addCleanup(environment.stop)
        for name, value in [('optional_image_url', ''), ('BOOKSHELF_CA_FILE', '')]:
            selected = patch.object(bookshelfAPI, name, value)
            selected.start()
            self.addCleanup(selected.stop)

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.assertFalse(self.thread.is_alive())

    async def test_no_fetch_edit_retains_matching_cover_and_drops_previous_item(self):
        selected = self.attachment('bookshelf-cover-image-book.png')
        previous = self.attachment('bookshelf-cover-image-other.png', 2)
        unrelated = self.attachment('notes.txt', 3)
        for cover, expected in [(selected, [unrelated, selected]),
                                (previous, [unrelated])]:
            with self.subTest(filename=cover.filename):
                embed = discord.Embed().set_image(url='https://old.invalid/?token=secret')
                attachments = await cover_attachments(
                    'book', embed, [unrelated, cover], fetch_missing=False)
                self.assertEqual(attachments, expected)
                self.assertEqual(embed.image.url,
                                 'attachment://' + selected.filename if cover is selected else None)
                self.assertNotIn('secret', json.dumps(embed.to_dict()))
        self.assertEqual(self.server.observed, [])

    async def test_protected_cover_becomes_native_attachment_without_url_token(self):
        embed = discord.Embed(title='Selected book')
        files = await cover_files('book-id', embed)
        try:
            self.assertEqual(self.server.observed, [('/api/items/book-id/cover', 'Bearer ' + TOKEN)])
            self.assertEqual(len(files), 1)
            self.assertIsInstance(files[0], discord.File)
            self.assertEqual(files[0].fp.read(), PNG)
            self.assertEqual(embed.image.url, 'attachment://' + files[0].filename)
            self.assertNotIn(TOKEN, json.dumps(embed.to_dict()))
            self.assertNotIn(TOKEN, files[0].filename)
        finally:
            for file in files:
                file.close()
                file.fp.close()
        self.assertTrue(files[0].fp.closed)

    async def test_delayed_page_keeps_its_selected_request_credential(self):
        with bookshelfAPI.bookshelf_token_context(TOKEN):
            provider = page_covers(['book-id'])
        embed = discord.Embed(title='Selected book')
        with patch.dict(os.environ, {'bookshelfToken': 'another-account'}):
            files = await provider(0, embed)
        try:
            self.assertEqual(self.server.observed, [('/api/items/book-id/cover', 'Bearer ' + TOKEN)])
            self.assertEqual(len(files), 1)
            self.assertEqual(files[0].fp.read(), PNG)
            self.assertEqual(embed.image.url, 'attachment://' + files[0].filename)
            self.assertNotIn(TOKEN, json.dumps(embed.to_dict()))
        finally:
            for file in files:
                file.close()
                file.fp.close()

    async def test_unauthenticated_page_does_not_borrow_a_later_login(self):
        with patch.dict(os.environ, {'bookshelfToken': ''}):
            provider = page_covers(['book-id'])
        embed = discord.Embed(title='Unavailable artwork')
        files = await provider(0, embed)
        self.assertEqual(files, [])
        self.assertIsNone(embed.image.url)
        self.assertEqual(self.server.observed, [('/api/items/book-id/cover', None)])

    async def test_alternate_image_origin_and_api_suffix_are_preserved(self):
        embed = discord.Embed(title='Alternate image source')
        with patch.object(bookshelfAPI, 'optional_image_url', self.origin + '/alternate/api'):
            files = await cover_files('alternate-id', embed, thumbnail=True)
        try:
            self.assertEqual(self.server.observed, [('/alternate/api/items/alternate-id/cover', 'Bearer ' + TOKEN)])
            self.assertEqual(files[0].fp.read(), PNG)
            self.assertEqual(embed.thumbnail.url, 'attachment://' + files[0].filename)
            self.assertNotIn(TOKEN, json.dumps(embed.to_dict()))
        finally:
            for file in files:
                file.close()
                file.fp.close()

    async def test_rejected_cover_removes_stale_image_without_uploading_error_body(self):
        embed = discord.Embed(title='Unavailable artwork')
        embed.set_image(url='https://old.invalid/cover?token=stale-credential')
        with patch.dict(os.environ, {'bookshelfToken': 'invalid-synthetic-token'}):
            with self.assertRaises(httpx.HTTPStatusError) as rejected:
                await cover_files('book-id', embed)
        self.assertEqual(rejected.exception.response.status_code, 403)
        self.assertIsNone(embed.image.url)
        self.assertNotIn('stale-credential', json.dumps(embed.to_dict()))
        self.assertEqual(self.server.observed[0][0], '/api/items/book-id/cover')

    async def test_native_no_cover_response_is_distinct_from_acquisition_failure(self):
        self.server.cover_status = 404
        self.server.cover_type = 'text/plain'
        self.server.cover_body = b'Not Found'
        embed = discord.Embed(title='No artwork')
        self.assertEqual(await cover_files('book-id', embed), [])
        self.assertIsNone(embed.image.url)

    async def test_attachment_boundary_preserves_failed_acquisition(self):
        for status, content_type, body, expected in [
            (500, 'text/plain', b'Unavailable', httpx.HTTPStatusError),
            (401, 'text/plain', b'Unauthorized', httpx.HTTPStatusError),
            (200, 'text/plain', b'Not an image', ValueError),
            (200, 'image/png', b'', ValueError),
        ]:
            with self.subTest(status=status, content_type=content_type, body=body):
                self.server.cover_status = status
                self.server.cover_type = content_type
                self.server.cover_body = body
                embed = discord.Embed(title='Retryable artwork')
                embed.set_image(url='https://old.invalid/stale.png')
                with self.assertRaises(expected):
                    await cover_attachments('book-id', embed)
                self.assertIsNone(embed.image.url)

    async def test_transport_failure_remains_identifiable_at_attachment_boundary(self):
        self.server.disconnect = True
        embed = discord.Embed(title='Retryable connection')
        with self.assertRaises(httpx.RequestError):
            await cover_attachments('book-id', embed)
        self.assertIsNone(embed.image.url)

    async def test_existing_web_cover_proxy_uses_header_auth_and_preserves_rejection(self):
        from fastapi import HTTPException
        from webui import cover_proxy

        response = await cover_proxy('proxy-item')
        self.assertEqual(response.body, PNG)
        self.assertEqual(response.media_type, 'image/png')
        self.assertEqual(self.server.observed, [('/api/items/proxy-item/cover', 'Bearer ' + TOKEN)])
        with patch.dict(os.environ, {'bookshelfToken': 'invalid-synthetic-token'}):
            with self.assertRaises(HTTPException) as rejected:
                await cover_proxy('proxy-item')
        self.assertEqual(rejected.exception.status_code, 403)
        self.assertEqual(self.server.observed[-1][0], '/api/items/proxy-item/cover')

    async def test_matching_cover_is_retained_without_another_http_fetch(self):
        for thumbnail in (False, True):
            role = 'thumbnail' if thumbnail else 'image'
            existing = self.attachment(f'bookshelf-cover-{role}-book-id.png')
            unrelated = self.attachment('notes.txt', 2)
            embed = discord.Embed(title='Same book')
            retained = await cover_attachments('book-id', embed, [existing, unrelated], thumbnail=thumbnail)
            self.assertEqual(retained, [unrelated, existing])
            field = embed.thumbnail if thumbnail else embed.image
            self.assertEqual(field.url, 'attachment://' + existing.filename)
        self.assertEqual(self.server.observed, [])

    async def test_new_book_replaces_owned_cover_and_preserves_other_attachments(self):
        previous = self.attachment('bookshelf-cover-image-old-book.png')
        thumbnail = self.attachment('bookshelf-cover-thumbnail-old-book.png', 2)
        notes = self.attachment('notes.txt', 3)
        embed = discord.Embed(title='New book')
        selected = await cover_attachments('new-book', embed, [previous, thumbnail, notes])
        try:
            self.assertEqual(selected[:2], [thumbnail, notes])
            self.assertIsInstance(selected[2], discord.File)
            self.assertEqual(selected[2].fp.read(), PNG)
            self.assertEqual(embed.image.url, 'attachment://' + selected[2].filename)
            self.assertEqual(self.server.observed, [('/api/items/new-book/cover', 'Bearer ' + TOKEN)])
        finally:
            selected[2].close()
            selected[2].fp.close()

    async def test_missing_replacement_drops_only_stale_owned_artwork(self):
        previous = self.attachment('bookshelf-cover-image-old-book.png')
        notes = self.attachment('notes.txt', 2)
        embed = discord.Embed(title='New book without artwork')
        embed.set_image(url='attachment://' + previous.filename)
        self.server.cover_status = 404
        self.server.cover_type = 'text/plain'
        self.server.cover_body = b'Not Found'
        selected = await cover_attachments('new-book', embed, [previous, notes])
        self.assertEqual(selected, [notes])
        self.assertIsNone(embed.image.url)


if __name__ == '__main__':
    unittest.main()
