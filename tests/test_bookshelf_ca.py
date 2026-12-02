import os
import ssl
import sys
import unittest
from unittest.mock import patch

import certifi
import requests

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'Scripts')))

import bookshelfAPI


class TestBookshelfCAFile(unittest.TestCase):
    def test_verify_defaults_to_true_without_ca_file(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('bookshelfCAFile', None)
            os.environ.pop('BOOKSHELF_CA_FILE', None)
            self.assertIs(bookshelfAPI._bookshelf_requests_verify(), True)
            self.assertIs(bookshelfAPI._bookshelf_httpx_verify(), True)

    def test_verify_uses_configured_ca_file(self):
        ca_file = certifi.where()
        with patch.dict(os.environ, {'bookshelfCAFile': ca_file}, clear=False):
            self.assertEqual(bookshelfAPI._bookshelf_requests_verify(), ca_file)
            self.assertIsInstance(bookshelfAPI._bookshelf_httpx_verify(), ssl.SSLContext)

    def test_missing_ca_file_fails_clearly(self):
        with patch.dict(os.environ, {'bookshelfCAFile': '/tmp/does-not-exist-ca.pem'}, clear=False):
            with self.assertRaises(FileNotFoundError):
                bookshelfAPI._bookshelf_requests_verify()

    def test_startup_ssl_error_fails_fast(self):
        env = {'bookshelfURL': 'https://abs.example.invalid', 'MAX_CONN_ATTEMPT': '10'}
        with patch.dict(os.environ, env, clear=False):
            os.environ.pop('bookshelfCAFile', None)
            os.environ.pop('BOOKSHELF_CA_FILE', None)
            with patch.object(bookshelfAPI.requests, 'get', side_effect=requests.exceptions.SSLError('unable to get local issuer certificate')) as mock_get:
                with self.assertRaises(SystemExit):
                    bookshelfAPI.bookshelf_test_connection()
                self.assertEqual(mock_get.call_count, 1)


if __name__ == '__main__':
    unittest.main()
