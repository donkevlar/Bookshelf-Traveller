"""Compare native discord.py playback controls with the existing SDK producer."""
import argparse
import asyncio
import hashlib
import importlib.util
import itertools
import json
from pathlib import Path
import sys

import discord


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def normalize_message_components(value):
    # These are Discord API defaults, not differences waived after a test failure.
    # Numeric component IDs identify instances; custom_id remains compared exactly.
    if isinstance(value, list):
        return [normalize_message_components(item) for item in value]
    if isinstance(value, dict):
        result = {key: normalize_message_components(item) for key, item in value.items()
                  if item is not None and key != 'id'}
        # Discord ignores required on message selects; it applies only in modals.
        # https://github.com/discord/discord-api-docs/blob/main/developers/components/reference.mdx
        if result.get('type') == 3:
            result.pop('required', None)
        if result.get('type') in [2, 3]:
            result.setdefault('disabled', False)
        if 'options' in result:
            for option in result['options']:
                option.setdefault('default', False)
        return result
    return value


def component_differences(expected, actual, path=''):
    if isinstance(expected, dict) and isinstance(actual, dict):
        for key in sorted(set(expected) | set(actual)):
            if key not in expected or key not in actual:
                yield {'path': path + '/' + key,
                       'expected': expected.get(key, '<absent>'), 'actual': actual.get(key, '<absent>')}
            else:
                yield from component_differences(expected[key], actual[key], path + '/' + key)
    elif isinstance(expected, list) and isinstance(actual, list):
        if len(expected) != len(actual):
            yield {'path': path + '/length', 'expected': len(expected), 'actual': len(actual)}
        for index, (left, right) in enumerate(zip(expected, actual)):
            yield from component_differences(left, right, path + '/' + str(index))
    elif expected != actual:
        yield {'path': path, 'expected': expected, 'actual': actual}


async def compare(baseline_program, output, max_cases, full=False):
    # The baseline capture owns the selected extent and its original SDK serialization.
    baseline = baseline_program.capture(max_cases)
    candidate = load('native_ui', Path(__file__).resolve().parent.parent / 'Scripts/ui_components.py')
    axes = baseline['selection']['axes']
    compared = 0
    for values in itertools.product(*(axis['values'] for axis in axes)):
        arguments = {}
        for axis, value in zip(axes, values):
            arguments[axis['argument']] = (
                [discord.SelectOption(label='Selection', value='selection') for _ in range(value)]
                if axis['kind'] == 'option_count' else value)
        view = candidate.get_playback_view(**arguments)
        try:
            actual = normalize_message_components(view.to_components())
            expected = normalize_message_components(baseline['payloads'][baseline['assignments'][compared]])
            if actual != expected:
                failure = {'case': compared, 'axes': list(values),
                           'expected': expected, 'actual': actual}
                (output / 'mismatch.json').write_text(json.dumps(failure, ensure_ascii=False, indent=2))
                differences = list(component_differences(expected, actual))
                displayed = []
                for difference in differences[:10]:
                    entry = dict(difference)
                    for field in ['expected', 'actual']:
                        value = entry[field]
                        rendered = json.dumps(value, ensure_ascii=False)
                        if len(rendered) > 200:
                            entry[field] = rendered[:200] + '…'
                    displayed.append(entry)
                compact = {'case': compared, 'axes': list(values), 'differences': displayed,
                           'omitted_differences': max(0, len(differences) - len(displayed))}
                print(json.dumps(failure if full else compact, ensure_ascii=False), file=sys.stderr, flush=True)
                raise AssertionError(f'Playback controls differ at case {compared}; see mismatch.json')
            compared += 1
        finally:
            view.stop()
    if compared != baseline['measured']['cases']:
        raise AssertionError('Comparison did not consume the complete selected baseline')
    result = {'cases': compared, 'baseline': baseline['input'],
              'candidate_sha256': hashlib.sha256(Path(candidate.__file__).read_bytes()).hexdigest(),
              'discord_version': discord.__version__,
              'normalization': ['omit null fields', 'ignore numeric instance id, preserve custom_id',
                                'disabled defaults false', 'option default defaults false',
                                'required is ignored on message selects per Discord component reference'],
              'unmeasured': ['callbacks and interaction routing', 'embed builders',
                             'other UI producers', 'Discord API/client rendering', 'receiver playback']}
    (output / 'comparison.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline-source', type=Path, required=True)
    parser.add_argument('--baseline-program', type=Path, required=True)
    parser.add_argument('--max-cases', type=int, required=True)
    parser.add_argument('--full', action='store_true', help='Print full mismatch payloads instead of bounded field differences')
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    # Baseline imports keep their own original UI module. Native UI loads under a distinct name.
    sys.path.insert(0, str(args.baseline_source / 'Scripts'))
    baseline = load('baseline_capture', args.baseline_program)
    asyncio.run(compare(baseline, args.output, args.max_cases, args.full))


if __name__ == '__main__':
    main()
