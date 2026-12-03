import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'Scripts')))

import bookshelfAPI


class TestAudioTracks(unittest.TestCase):
    def test_session_tracks_use_server_offsets_and_index_order(self):
        session_data = {
            'audioTracks': [
                {'index': 2, 'startOffset': 100, 'duration': 50, 'contentUrl': '/api/items/book/file/ino2'},
                {'index': 1, 'startOffset': 0, 'duration': 100, 'contentUrl': '/api/items/book/file/ino1'},
            ]
        }
        tracks = bookshelfAPI._build_audio_tracks(
            session_data, {}, 'book', 'https://abs.example', 'secret'
        )
        self.assertEqual([track['index'] for track in tracks], [1, 2])
        self.assertEqual([track['startOffset'] for track in tracks], [0.0, 100.0])
        self.assertTrue(tracks[0]['url'].endswith('/api/items/book/file/ino1?token=secret'))

    def test_session_tracks_prefer_direct_file_url_over_hls_content_url(self):
        session_data = {
            'audioTracks': [
                {'index': 1, 'startOffset': 0, 'duration': 100, 'contentUrl': '/hls/session/master.m3u8'},
            ]
        }
        library_item = {
            'media': {
                'audioFiles': [
                    {'index': 1, 'ino': 'ino1', 'duration': 100, 'metadata': {'filename': '01.mp3'}},
                ]
            }
        }
        tracks = bookshelfAPI._build_audio_tracks(
            session_data, library_item, 'book', 'https://abs.example', 'secret'
        )
        self.assertEqual(tracks[0]['url'], 'https://abs.example/api/items/book/file/ino1?token=secret')

    def test_session_tracks_pair_files_by_position_not_raw_index_base(self):
        session_data = {
            'audioTracks': [
                {'index': 1, 'startOffset': 0, 'duration': 100, 'contentUrl': '/hls/session/master.m3u8'},
                {'index': 2, 'startOffset': 100, 'duration': 80, 'contentUrl': '/hls/session/master.m3u8'},
            ]
        }
        library_item = {
            'media': {
                'audioFiles': [
                    {'index': 0, 'ino': 'ino1', 'duration': 100, 'metadata': {'filename': '01.mp3'}},
                    {'index': 1, 'ino': 'ino2', 'duration': 80, 'metadata': {'filename': '02.mp3'}},
                ]
            }
        }
        tracks = bookshelfAPI._build_audio_tracks(
            session_data, library_item, 'book', 'https://abs.example', 'secret'
        )
        self.assertEqual([track['url'] for track in tracks], [
            'https://abs.example/api/items/book/file/ino1?token=secret',
            'https://abs.example/api/items/book/file/ino2?token=secret',
        ])

    def test_select_audio_track_never_seeks_exactly_to_eof(self):
        tracks = [
            {'index': 1, 'startOffset': 0.0, 'duration': 100.0, 'url': 'https://abs.example/1'},
        ]
        position, track, offset = bookshelfAPI.select_audio_track(tracks, 500)
        self.assertEqual(position, 0)
        self.assertEqual(offset, 99.5)

    def test_fallback_audio_files_sorted_by_server_index(self):
        library_item = {
            'media': {
                'audioFiles': [
                    {'index': 2, 'ino': 'ino2', 'duration': 40, 'metadata': {'filename': '02.mp3'}},
                    {'index': 1, 'ino': 'ino1', 'duration': 60, 'metadata': {'filename': '01.mp3'}},
                ]
            }
        }
        tracks = bookshelfAPI._build_audio_tracks(
            {}, library_item, 'book', 'https://abs.example', 'secret'
        )
        self.assertEqual([track['index'] for track in tracks], [1, 2])
        self.assertEqual([track['startOffset'] for track in tracks], [0.0, 60.0])

    def test_select_audio_track_maps_global_time_to_local_offset(self):
        tracks = [
            {'index': 1, 'startOffset': 0, 'duration': 100, 'url': 'one'},
            {'index': 2, 'startOffset': 100, 'duration': 50, 'url': 'two'},
        ]
        position, track, offset = bookshelfAPI.select_audio_track(tracks, 125)
        self.assertEqual(position, 1)
        self.assertEqual(track['url'], 'two')
        self.assertEqual(offset, 25.0)

    def test_podcast_prefers_direct_fallback_ino_over_session_content_url(self):
        session_data = {
            'audioTracks': [
                {'index': 1, 'startOffset': 0, 'duration': 1800, 'title': 'Ep 1', 'contentUrl': '/s/item/pod1/ep1.mp3'},
            ]
        }
        library_item = {
            'media': {
                'episodes': [
                    {'id': 'ep1', 'audioFile': {'ino': 'ep_ino_1', 'duration': 1800}},
                ]
            }
        }
        tracks = bookshelfAPI._build_audio_tracks(
            session_data, library_item, 'pod1', 'https://abs.example', 'secret',
            fallback_ino='ep_ino_1', fallback_duration=1800
        )
        self.assertEqual(len(tracks), 1)
        self.assertEqual(tracks[0]['url'], 'https://abs.example/api/items/pod1/file/ep_ino_1?token=secret')
        self.assertEqual(tracks[0]['duration'], 1800.0)

    def test_excluded_audio_files_are_skipped_in_multi_track_pairing(self):
        session_data = {
            'audioTracks': [
                {'index': 1, 'startOffset': 0, 'duration': 100, 'contentUrl': '/hls/session/master.m3u8'},
                {'index': 2, 'startOffset': 100, 'duration': 80, 'contentUrl': '/hls/session/master.m3u8'},
            ]
        }
        library_item = {
            'media': {
                'audioFiles': [
                    {'index': 0, 'ino': 'excluded_ino', 'exclude': True, 'duration': 10, 'metadata': {'filename': 'intro.mp3'}},
                    {'index': 1, 'ino': 'ino1', 'exclude': False, 'duration': 100, 'metadata': {'filename': '01.mp3'}},
                    {'index': 2, 'ino': 'ino2', 'exclude': False, 'duration': 80, 'metadata': {'filename': '02.mp3'}},
                ]
            }
        }
        tracks = bookshelfAPI._build_audio_tracks(
            session_data, library_item, 'book', 'https://abs.example', 'secret'
        )
        self.assertEqual([track['url'] for track in tracks], [
            'https://abs.example/api/items/book/file/ino1?token=secret',
            'https://abs.example/api/items/book/file/ino2?token=secret',
        ])

    def test_s_item_content_url_appends_token(self):
        url = bookshelfAPI._audio_track_url('/s/item/book/01.mp3', 'https://abs.example', 'secret')
        self.assertEqual(url, 'https://abs.example/s/item/book/01.mp3?token=secret')

    def test_voice_adapter_invokes_source_on_end_callback(self):
        from unittest.mock import MagicMock
        import voice_adapter as va

        mock_loop = MagicMock()
        mock_loop.call_soon_threadsafe.side_effect = lambda fn, *a, **kw: fn(*a, **kw)
        mock_client = MagicMock(loop=mock_loop)
        adapter = va.VoiceAdapter(mock_client)

        captured_after = {}
        mock_vc = MagicMock()
        mock_vc.is_connected.return_value = True
        mock_vc.is_playing.return_value = False
        mock_vc.is_paused.return_value = False

        def fake_play(src, after=None):
            captured_after['fn'] = after

        mock_vc.play.side_effect = fake_play
        adapter.voice_clients[123] = mock_vc

        called_with = []
        source = MagicMock()
        source._on_end = lambda err: called_with.append(err)

        adapter.play(123, source)
        self.assertIn('fn', captured_after)
        captured_after['fn'](None)
        self.assertEqual(called_with, [None])


if __name__ == '__main__':
    unittest.main()
