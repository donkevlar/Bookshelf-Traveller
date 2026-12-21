import os
import unittest
from unittest.mock import AsyncMock, Mock, patch

from test_audio_import import import_audio


def feed(ids):
    return [{'id': i, 'title': f'Episode {i}', 'audioFile': {'ino': i}} for i in ids]


class TestPodcastNavigation(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        audio = import_audio()
        self.api = audio.c
        self.player = object.__new__(audio.AudioPlayBack)
        self.player.bookItemID = 'show'
        self.player.sessionID = 'current'
        self.player.play_state = 'playing'
        self.player.voice_state = Mock()
        self.player.session_update = Mock(running=True)
        self.player._build_track_audio = Mock()
        self.enterContext(patch.dict(os.environ, bookshelfURL='https://abs.example', bookshelfToken='token'))
        self.refresh = self.enterContext(patch.object(self.api, 'bookshelf_get_podcast_episodes', new_callable=AsyncMock))
        self.close = self.enterContext(patch.object(self.api, 'bookshelf_close_session', new_callable=AsyncMock))
        self.enterContext(patch.object(self.api, 'bookshelf_cover_image', new_callable=AsyncMock))
        self.requests = self.enterContext(patch.object(self.api, 'bookshelf_conn', new_callable=AsyncMock))
        self.requests.side_effect = self.respond

    def respond(self, *, endpoint, **kwargs):
        response = Mock(status_code=200)
        if endpoint == '/items/show':
            response.json.return_value = {'mediaType': 'podcast'}
        else:
            response.json.return_value = {
                'id': 'new', 'episodeId': endpoint.split('/')[-1], 'duration': 60,
                'libraryItem': {'media': {'episodes': self.refresh.return_value}},
            }
        return response

    async def test_selected_episode_survives_feed_changes(self):
        for position, move, updated in [
            (0, {'relative_move': 1}, '321'),
            (0, {'relative_move': 1}, '4321'),
            (2, {'relative_move': -1}, '4321'),
            (0, {'target_index': 1}, '132'),
            (0, {'relative_move': 1}, '21'),
        ]:
            with self.subTest(move=move, feed=updated):
                self.player.podcastEpisodes = feed('321')
                self.player.currentEpisodeIndex = position
                self.refresh.return_value = feed(updated)
                self.refresh.reset_mock()
                self.assertTrue(await self.player.move_to_podcast_episode(**move))
                self.assertEqual(self.requests.await_args.kwargs['endpoint'], '/items/show/play/2')
                self.refresh.assert_awaited_once_with('show')
                self.assertEqual(self.player.episodeId, '2')
                self.assertEqual(self.player.currentEpisodeTitle, 'Episode 2')
                self.assertEqual(self.player.currentEpisodeIndex, updated.index('2'))
                self.assertEqual(self.player.podcastEpisodes, feed(updated))
                self.assertEqual(self.player.isFirstEpisode, updated.startswith('2'))
                self.assertEqual(self.player.isLastEpisode, updated.endswith('2'))

    async def test_unavailable_selection_keeps_current_session(self):
        for updated in ['31', '3', '', '3221']:
            with self.subTest(feed=updated):
                self.player.setup_podcast_context(feed('321'), 0)
                self.refresh.return_value = feed(updated)
                self.assertFalse(await self.player.move_to_podcast_episode(relative_move=1))
                self.player.voice_state.stop.assert_not_called()
                self.close.assert_not_awaited()
                self.requests.assert_not_awaited()
                self.assertEqual(self.player.currentEpisodeIndex, 0)

    async def test_session_changed_while_refreshing(self):
        self.player.setup_podcast_context(feed('321'), 0)

        async def refresh(item_id):
            self.player.sessionID = 'another'
            return feed('4321')

        self.refresh.side_effect = refresh
        self.assertFalse(await self.player.move_to_podcast_episode(relative_move=1))
        self.close.assert_not_awaited()
        self.player.voice_state.stop.assert_not_called()

    async def test_invalid_index_does_not_play_latest(self):
        for index in (-1, 3):
            result = await self.api.bookshelf_audio_obj('show', index, feed('321'))
            self.assertIsNone(result)
        self.assertFalse(any(call.kwargs.get('POST') for call in self.requests.await_args_list))
