import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'Scripts')))

from default_commands import PrimaryCommands


class TestTitleAutocomplete(unittest.IsolatedAsyncioTestCase):
    async def test_search_marks_finished_books_without_changing_item_ids(self):
        commands = object.__new__(PrimaryCommands)
        books = [{'title': 'Example One', 'id': 'one'}, {'title': 'Example Two', 'id': 'two'}]
        ctx = SimpleNamespace(input_text='Example', send=AsyncMock())
        with patch('bookshelfAPI.bookshelf_title_search', return_value=books), \
             patch('bookshelfAPI.bookshelf_item_progress',
                   side_effect=[{'finished': 'True'}, {'finished': 'False'}]):
            await commands.search_media_auto_complete(ctx)
        ctx.send.assert_awaited_once_with(choices=[
            {'name': '✅ Example One', 'value': 'one'},
            {'name': 'Example Two', 'value': 'two'},
        ])
