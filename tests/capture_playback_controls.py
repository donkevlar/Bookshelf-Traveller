"""Capture the existing playback-control producer, without a Discord connection."""
import argparse
import asyncio
import hashlib
import importlib.metadata
import inspect
import itertools
import json
import math
from pathlib import Path
import time

from discord import SelectOption
import ui_components


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


async def capture(max_cases):
    started = time.perf_counter()
    parameters = inspect.signature(ui_components.get_playback_view).parameters
    booleans = [name for name, parameter in parameters.items() if type(parameter.default) is bool]
    axes = [{'argument': 'play_state', 'kind': 'value', 'values': ['playing', 'paused']}]
    axes.extend({'argument': name, 'kind': 'value', 'values': [False, True]} for name in booleans)
    axes.extend({'argument': name, 'kind': 'option_count', 'values': [0, 1]}
                for name in ['episode_options', 'series_options'])
    count = math.prod(len(axis['values']) for axis in axes)
    if count > max_cases:
        raise ValueError(f'Selected extent has {count} cases, exceeding caller budget {max_cases}; none captured')
    selected = {axis['argument'] for axis in axes}
    defaulted = [name for name in parameters if name not in selected]
    payloads = {}
    assignments = []
    for values in itertools.product(*(axis['values'] for axis in axes)):
        arguments = {}
        for axis, value in zip(axes, values):
            if axis['kind'] == 'option_count':
                arguments[axis['argument']] = [SelectOption(label='Selection', value='selection')
                                               for _ in range(value)]
            else:
                arguments[axis['argument']] = value
        view = ui_components.get_playback_view(**arguments)
        try:
            payload = view.to_components()
        finally:
            view.stop()
        if not 1 <= len(payload) <= 5:
            raise ValueError(f'Invalid Discord row count at case {len(assignments)}')
        identifiers = []
        for row in payload:
            if row.get('type') != 1 or not 1 <= len(row['components']) <= 5:
                raise ValueError(f'Invalid Discord action row at case {len(assignments)}')
            identifiers.extend(component['custom_id'] for component in row['components'])
        if len(identifiers) != len(set(identifiers)):
            raise ValueError(f'Duplicate component identifier at case {len(assignments)}')
        key = digest(encode(payload))
        payloads.setdefault(key, payload)
        assignments.append(key)
    return {
        'schema': 'bookshelf-traveller-playback-controls/1',
        'producer': {'path': 'tests/capture_playback_controls.py',
                     'sha256': digest(Path(__file__).read_bytes())},
        'input': {'path': 'Scripts/ui_components.py',
                  'sha256': digest(Path(ui_components.__file__).read_bytes()),
                  'callable': 'get_playback_view'},
        'library': {'name': 'discord.py',
                    'version': importlib.metadata.version('discord.py')},
        'selection': {'axes': axes, 'order': 'itertools.product in listed axis order',
                      'defaulted_arguments': defaulted, 'declared_cases': count},
        'measured': {'cases': len(assignments), 'distinct_payloads': len(payloads),
                     'elapsed_seconds': time.perf_counter() - started},
        'assignments': assignments,
        'payloads': payloads,
        'unmeasured': ['Other play_state values and menu contents/counts',
                       'Embed builders, commands, permissions, callbacks and timers',
                       'Discord API acceptance, client pixels and receiver playback'],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--max-cases', type=int, required=True)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    if args.max_cases < 1:
        parser.error('--max-cases must be positive')
    result = asyncio.run(capture(args.max_cases))
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / 'playback-controls.json').write_bytes(encode(result) + b'\n')
    print(json.dumps({'cases': result['measured']['cases'],
                      'distinct_payloads': result['measured']['distinct_payloads'],
                      'elapsed_seconds': result['measured']['elapsed_seconds']}))


if __name__ == '__main__':
    main()
