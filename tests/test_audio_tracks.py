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


if __name__ == '__main__':
    unittest.main()
