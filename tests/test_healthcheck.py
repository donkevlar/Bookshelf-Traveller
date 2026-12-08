"""Exercise health probes against isolated HTTP failures, never live services."""
import asyncio
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import requests

SCRIPTS = Path(__file__).resolve().parent.parent / 'Scripts'
sys.path.insert(0, str(SCRIPTS))


class ProbeHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        self.server.request_seen.set()
        if self.server.mode == 'stall':
            self.server.release.wait(8)
            return
        body = json.dumps({
            'user': {'token': 'fixture-token', 'username': 'fixture', 'type': 'root'}
        }).encode()
        self.send_response(401 if self.server.mode == 'reject' else 200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *args):
        pass


class TestHealthcheck(unittest.IsolatedAsyncioTestCase):
    def server(self, mode):
        server = ThreadingHTTPServer(('127.0.0.1', 0), ProbeHandler)
        server.mode = mode
        server.request_seen = threading.Event()
        server.release = threading.Event()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def cleanup():
            server.release.set()
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive(), 'Fault server survived cleanup')

        self.addCleanup(cleanup)
        return server

    def environment(self, server):
        return {
            **os.environ,
            'bookshelfURL': 'http://127.0.0.1:' + str(server.server_port),
            'bookshelfToken': 'fixture-token',
            'bookshelfCAFile': '',
            'BOOKSHELF_CA_FILE': '',
        }

    def run_probe(self, mode):
        server = self.server(mode)
        with tempfile.TemporaryDirectory() as folder:
            result = subprocess.run(
                [sys.executable, '-B', str(SCRIPTS / 'healthcheck.py')],
                cwd=folder, env=self.environment(server),
                capture_output=True, text=True, timeout=6,
            )
            self.assertTrue(server.request_seen.is_set())
            return result, (Path(folder) / 'db' / 'wishlist.db').exists()

    async def test_authenticated_service_and_sqlite_are_healthy(self):
        result, database_created = self.run_probe('ready')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('HEALTHCHECK SUCCEEDED!', result.stdout)
        self.assertTrue(database_created)

    async def test_rejected_authentication_is_unhealthy(self):
        result, database_created = self.run_probe('reject')
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('HEALTHCHECK FAILED', result.stderr)
        self.assertFalse(database_created)

    async def test_stalled_http_exits_before_docker_deadline(self):
        result, database_created = self.run_probe('stall')
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('HEALTHCHECK FAILED', result.stderr)
        self.assertFalse(database_created)

    async def test_stalled_database_is_cancelled(self):
        healthcheck = importlib.import_module('healthcheck')
        cancelled = asyncio.Event()

        async def stalled_database():
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        with patch.object(healthcheck, 'bookshelf_user_login',
                          return_value={'token': 'fixture-token'}), \
             patch.object(healthcheck, 'check_database_connection',
                          side_effect=stalled_database):
            self.assertEqual(await healthcheck.main(), 1)
        self.assertTrue(cancelled.is_set())

    async def test_login_timeout_reaches_both_http_authentication_paths(self):
        api = importlib.import_module('bookshelfAPI')
        server = self.server('stall')
        for arguments in (
            {'token': 'fixture-token'},
            {'username': 'fixture', 'password': 'fixture-password'},
        ):
            with self.subTest(arguments=list(arguments)), \
                 patch.dict(os.environ, self.environment(server)), \
                 self.assertRaises(requests.exceptions.ReadTimeout):
                api.bookshelf_user_login(**arguments, timeout=(0.2, 0.2))


if __name__ == '__main__':
    unittest.main()
