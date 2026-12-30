"""Test FFmpeg audio decoding, volume, seeking, and HTTP/HTTPS stream recovery."""

import struct
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import discord

from test_audio_import import import_audio


class TestAudioFFmpeg(unittest.TestCase):
    def setUp(self):
        audio = import_audio()
        from voice_adapter import VoiceAdapter

        self.extension = object.__new__(audio.AudioPlayBack)
        audio.AudioPlayBack.__init__(
            self.extension, SimpleNamespace(voice_adapter=Mock(spec=VoiceAdapter))
        )
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'stereo.wav'
        # Two distinct seconds: signed 16-bit little-endian stereo at 48 kHz.
        self.first = struct.pack('<hh', 12000, -8000)
        self.second = struct.pack('<hh', -4000, 16000)
        with wave.open(str(self.path), 'wb') as output:
            output.setnchannels(2)
            output.setsampwidth(2)
            output.setframerate(48000)
            output.writeframes(self.first * 48000 + self.second * 48000)

    def decoded_frame(self, position=0.0, volume=1.0, start_offset=0.0):
        self.extension.volume = volume
        track = {'url': str(self.path), 'startOffset': start_offset, 'duration': 2}
        source = self.extension._build_track_audio(track, position)
        self.addCleanup(source.cleanup)
        self.assertIsInstance(source, discord.PCMVolumeTransformer)
        self.assertIsInstance(source.original, discord.FFmpegPCMAudio)
        process = source.original._process
        print('PCM decoder:', process.args[0], flush=True)
        try:
            frame = source.read()
        finally:
            source.cleanup()
        self.assertIsNotNone(process.poll(), 'Decoder process survived cleanup')
        self.assertEqual(len(frame), 3840, 'Expected one 20 ms stereo PCM frame')
        return frame

    def test_real_decoder_applies_mute_half_and_unity(self):
        for volume, expected in (
            (0.0, bytes(3840)),
            (0.5, struct.pack('<hh', 6000, -4000) * 960),
            (1.0, self.first * 960),
        ):
            with self.subTest(volume=volume):
                self.assertEqual(self.decoded_frame(volume=volume), expected)

    def test_seek_selects_decoded_content_not_just_reported_time(self):
        original = self.decoded_frame()
        sought = self.decoded_frame(position=1.0)
        self.assertEqual(original, self.first * 960)
        self.assertEqual(sought, self.second * 960)
        self.assertNotEqual(original, sought)

    def test_global_position_is_relative_to_selected_track(self):
        self.assertEqual(
            self.decoded_frame(position=61.0, start_offset=60.0),
            self.second * 960,
        )

    @contextmanager
    def media_server(self, *, encrypted=False, disconnect=False):
        payload = self.path.read_bytes()
        offsets = []
        interruptions = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path != '/stereo.wav':
                    self.send_error(404)
                    return
                requested = self.headers.get('Range', 'bytes=0-')
                offset = int(requested.removeprefix('bytes=').split('-')[0])
                offsets.append(offset)
                if offset >= len(payload):
                    self.send_response(416)
                    self.send_header('Content-Range', f'bytes */{len(payload)}')
                    self.end_headers()
                    return
                self.send_response(206 if 'Range' in self.headers else 200)
                self.send_header('Accept-Ranges', 'bytes')
                self.send_header('Content-Type', 'audio/wav')
                self.send_header('Content-Length', str(len(payload) - offset))
                if 'Range' in self.headers:
                    self.send_header('Content-Range', f'bytes {offset}-{len(payload) - 1}/{len(payload)}')
                self.send_header('Connection', 'close')
                self.end_headers()
                # Interrupt the audio-data request, after the WAV header probe.
                if disconnect and not interruptions and offset > 0:
                    end = offset + (len(payload) - offset) // 2
                    interruptions.append(end)
                else:
                    end = len(payload)
                try:
                    self.wfile.write(payload[offset:end])
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                self.close_connection = True

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        try:
            if encrypted:
                certificate = self.path.parent / 'fixture CA.pem'
                key = self.path.parent / 'key.pem'
                subprocess.run([
                    'openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
                    '-keyout', str(key), '-out', str(certificate), '-days', '1',
                    '-subj', '/CN=127.0.0.1', '-addext', 'subjectAltName=IP:127.0.0.1',
                ], check=True, timeout=10, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                context.load_cert_chain(str(certificate), str(key))
                server.socket = context.wrap_socket(server.socket, server_side=True)
            with patch.dict(os.environ, {
                'bookshelfCAFile': str(certificate) if encrypted else '',
                'BOOKSHELF_CA_FILE': '',
            }):
                thread.start()
                scheme = 'https' if encrypted else 'http'
                yield f'{scheme}://127.0.0.1:{server.server_port}/stereo.wav', offsets, interruptions
        finally:
            if thread.is_alive():
                server.shutdown()
                thread.join(timeout=3)
            server.server_close()
            self.assertFalse(thread.is_alive(), 'HTTP fixture survived cleanup')

    def decode_stream(self, url, *, expect_success=True):
        self.extension.volume = 1.0
        source = self.extension._build_track_audio(
            {'url': url, 'startOffset': 0, 'duration': 2}, 0)
        process = source.original._process
        data, errors = [], []
        finished = threading.Event()

        def receive():
            try:
                while frame := source.read():
                    data.append(frame)
            except Exception as error:
                errors.append(error)
            finally:
                finished.set()

        reader = threading.Thread(target=receive, daemon=True)
        started = time.perf_counter()
        reader.start()
        try:
            self.assertTrue(finished.wait(15), 'Decoder did not finish within the fixture deadline')
            if errors:
                raise errors[0]
            returncode = process.wait(timeout=3)
            if url.startswith("https://"):
                inputs = process.args[:process.args.index("-i")]
                self.assertIn("-tls_verify", inputs)
                self.assertEqual(inputs[inputs.index("-tls_verify") + 1], "1")
            if expect_success:
                self.assertEqual(returncode, 0, 'Decoder exited unsuccessfully')
            else:
                self.assertNotEqual(returncode, 0, 'Decoder accepted the rejected source')
            return b''.join(data), time.perf_counter() - started
        finally:
            source.cleanup()
            reader.join(timeout=3)
            self.assertFalse(reader.is_alive(), 'PCM reader survived decoder cleanup')
            self.assertIsNotNone(process.poll(), 'Decoder survived cleanup')

    def test_http_and_https_deliver_the_same_complete_pcm(self):
        for encrypted in [False, True]:
            with self.subTest(https=encrypted), self.media_server(encrypted=encrypted) as (url, offsets, _):
                pcm, elapsed = self.decode_stream(url)
                self.assertEqual(pcm, self.first * 48000 + self.second * 48000)
                print(json.dumps({'https': encrypted, 'disconnect': False, 'pcm_bytes': len(pcm),
                                  'elapsed_seconds': elapsed, 'request_offsets': offsets}), flush=True)

    def test_https_rejects_untrusted_certificate_without_custom_ca(self):
        with self.media_server(encrypted=True) as (url, offsets, _), patch.dict(os.environ, {
                'bookshelfCAFile': '', 'BOOKSHELF_CA_FILE': ''}):
            pcm, _ = self.decode_stream(url, expect_success=False)
        self.assertEqual(pcm, b'')
        self.assertEqual(offsets, [])

    def test_http_and_https_resume_a_truncated_response_without_audio_loss(self):
        for encrypted in [False, True]:
            with self.subTest(https=encrypted), self.media_server(
                    encrypted=encrypted, disconnect=True) as (url, offsets, interruptions):
                pcm, elapsed = self.decode_stream(url)
                self.assertEqual(pcm, self.first * 48000 + self.second * 48000)
                self.assertGreater(len(offsets), 1, 'Fixture did not exercise a resumed request')
                self.assertTrue(any(offset > 0 for offset in offsets), 'No byte-range resume observed')
                self.assertEqual(len(interruptions), 1, 'Fixture did not interrupt the audio-data request')
                self.assertTrue(any(offset >= interruptions[0] for offset in offsets),
                                'No resumed request after the interrupted data offset')
                print(json.dumps({'https': encrypted, 'disconnect': True, 'pcm_bytes': len(pcm),
                                  'elapsed_seconds': elapsed, 'request_offsets': offsets}), flush=True)


if __name__ == '__main__':
    unittest.main()
