import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'Scripts')))

from default_commands import PrimaryCommands


class TestTitleAutocomplete(unittest.IsolatedAsyncioTestCase):
    async def test_search_marks_finished_books_without_changing_item_ids(self):
        commands = object.__new__(PrimaryCommands)
        books = [{'title': 'Example One', 'id': 'one'}, {'title': 'Example Two', 'id': 'two'}]
        with patch('bookshelfAPI.bookshelf_title_search', return_value=books), \
             patch('bookshelfAPI.bookshelf_item_progress',
                   side_effect=[{'finished': 'True'}, {'finished': 'False'}]):
            choices = await commands.search_media_auto_complete(None, 'Example')
        self.assertEqual([choice.to_dict() for choice in choices], [
            {'name': '✅ Example One', 'value': 'one'},
            {'name': 'Example Two', 'value': 'two'},
        ])
