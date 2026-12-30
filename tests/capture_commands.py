"""Capture native SDK command registration offline, one process per bot mode."""
import argparse
import asyncio
import hashlib
import importlib.metadata
import json
from pathlib import Path
import runpy
import socket
import sys
import time
from unittest.mock import AsyncMock, patch
from contextlib import ExitStack

import discord
import dotenv


def capture(admin, multi_user):
    scripts = Path(__file__).resolve().parent.parent / 'Scripts'
    sys.path.insert(0, str(scripts))
    started = time.perf_counter()
    async def register():
        with ExitStack() as guards:
            guards.enter_context(patch.object(dotenv, 'load_dotenv', return_value=False))
            guards.enter_context(patch.object(socket.socket, 'connect', side_effect=AssertionError('network access')))
            guards.enter_context(patch.object(discord.Client, 'start', AsyncMock(side_effect=AssertionError('gateway startup'))))
            import settings
            guards.enter_context(patch.object(settings, 'MULTI_USER', multi_user))
            guards.enter_context(patch.object(settings, 'DISCORD_TOKEN', 'unused-test-token'))
            module = runpy.run_path(str(scripts / 'main.py'), run_name='command_capture')
            bot = module['bot']
            # setup_hook resolves this imported function through its own globals.
            guards.enter_context(patch.dict(bot.setup_hook.__func__.__globals__,
                                            conn_test=AsyncMock(return_value=admin)))
            guards.enter_context(patch.object(bot.tree, 'sync', AsyncMock()))
            async with bot:
                await bot.setup_hook()
                extensions = sorted(bot.extensions)
                required = {'default_commands', 'context-menus', 'subscription_task', 'wishlist', 'audio'}
                if admin and not multi_user:
                    required.add('administration')
                if multi_user:
                    required.add('multi_user')
                if set(extensions) != required:
                    raise AssertionError(f'Wrong registered extension set: {extensions}')
                commands = []
                for command in bot.tree.get_commands():
                    commands.append({
                        'scope': 'global', 'name': command.qualified_name,
                        'payload': command.to_dict(bot.tree),
                        'autocomplete': sorted(parameter.name for parameter in
                                               getattr(command, 'parameters', [])
                                               if parameter.autocomplete),
                        'checks': [check.__qualname__ for check in command.checks],
                    })
                if not commands:
                    raise AssertionError('Empty command registry')
                bot.tree.sync.assert_awaited_once_with()
                return {
                    'extensions': extensions,
                    'commands': sorted(commands, key=lambda entry: (entry['payload']['type'], entry['name'])),
                    'components': {
                        'ownership': 'discord.ui.View instances created by their consumers',
                        'capture': 'playback-controls and native Cog callback checks',
                        'live_dispatch': 'unmeasured',
                    },
                }

    registered = asyncio.run(register())
    return {
        'schema': 'bookshelf-traveller-command-registration/1',
        'selection': {'admin': admin, 'multi_user': multi_user},
        'library': {'name': 'discord.py',
                    'version': importlib.metadata.version('discord.py')},
        'sources': {str(path.relative_to(scripts.parent)): hashlib.sha256(path.read_bytes()).hexdigest()
                    for path in sorted(scripts.glob('*.py'))},
        'producer_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'registered': registered,
        'elapsed_seconds': time.perf_counter() - started,
        'unmeasured': ['Discord API acceptance and permissions enforcement',
                       'Command execution, scheduled callbacks and receiver playback',
                       'Rendered client pixels and live gateway events'],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--admin', choices=['yes', 'no'], required=True)
    parser.add_argument('--multi-user', choices=['yes', 'no'], required=True)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    result = capture(args.admin == 'yes', args.multi_user == 'yes')
    args.output.write_text(json.dumps(result, sort_keys=True, indent=2) + '\n')
    print(json.dumps({'selection': result['selection'],
                      'commands': len(result['registered']['commands']),
                      'extensions': len(result['registered']['extensions'])}))


if __name__ == '__main__':
    main()
