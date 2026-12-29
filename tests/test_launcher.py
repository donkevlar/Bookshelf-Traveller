import io
import logging
import multiprocessing
import os
from pathlib import Path
import signal
import sys
import time
import unittest
from functools import partial
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parent.parent / 'Scripts'
sys.path.insert(0, str(SCRIPTS))

import launcher


def service_fixture(ready, peers, delay, code, stubborn=False):
    if stubborn:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    ready.set()
    for peer in peers:
        if not peer.wait(2):
            raise SystemExit(99)
    time.sleep(delay)
    if code:
        raise SystemExit(code)


def launch_fixture(connection, enabled, ready, failing_role, code, stubborn):
    context = multiprocessing.get_context('fork')
    output = io.StringIO()
    handler = logging.StreamHandler(output)
    launcher.logger.addHandler(handler)
    targets = {}
    processes = []
    def create_process(*args, **kwargs):
        process = context.Process(*args, **kwargs)
        processes.append(process)
        return process
    for role in ('WebUI', 'Bot'):
        targets[role] = partial(
            service_fixture, ready[role],
            [ready[peer] for peer in enabled],
            0.1 if role == failing_role else (8 if stubborn else 4),
            code if role == failing_role else 0,
            stubborn and role != failing_role,
        )
    started = time.monotonic()
    result = 0
    try:
        with patch.dict(os.environ, {
            'WEBUI_ENABLED': str('WebUI' in enabled).lower(),
            'BOT_ENABLED': str('Bot' in enabled).lower(),
        }), patch.object(launcher, 'Process', create_process), \
                patch.object(launcher, 'run_webui', targets['WebUI']), \
                patch.object(launcher, 'run_bot', targets['Bot']):
            try:
                launcher.main_launcher()
            except SystemExit as error:
                result = error.code
        connection.send({
            'code': result,
            'elapsed': time.monotonic() - started,
            'children': [child.pid for child in multiprocessing.active_children()],
            'exitcodes': {child.name: child.exitcode for child in processes},
            'started': [role for role, event in ready.items() if event.is_set()],
            'log': output.getvalue(),
        })
    finally:
        for child in multiprocessing.active_children():
            child.kill()
            child.join(timeout=2)
        launcher.logger.removeHandler(handler)
        connection.close()


@unittest.skipUnless('fork' in multiprocessing.get_all_start_methods(),
                     'Requires fork for isolated launcher fixtures')
class TestLauncher(unittest.TestCase):
    def run_launcher(self, enabled, failing_role=None, code=7,
                     shutdown_signal=None, stubborn=False):
        context = multiprocessing.get_context('fork')
        receiver, sender = context.Pipe(duplex=False)
        ready = {role: context.Event() for role in ('WebUI', 'Bot')}
        process = context.Process(target=launch_fixture, args=(
            sender, enabled, ready, failing_role, code, stubborn,
        ))
        process.start()
        sender.close()
        try:
            if shutdown_signal is not None:
                for role in enabled:
                    self.assertTrue(ready[role].wait(3), role)
                os.kill(process.pid, shutdown_signal)
            self.assertTrue(receiver.poll(12), 'Launcher exceeded fixture deadline')
            result = receiver.recv()
            process.join(timeout=2)
            self.assertFalse(process.is_alive())
            self.assertEqual(process.exitcode, 0)
            self.assertEqual(result['children'], [], result)
            self.assertCountEqual(result['started'], enabled, result)
            return result
        finally:
            if process.is_alive():
                process.terminate()
                process.join(timeout=2)
            if process.is_alive():
                process.kill()
                process.join(timeout=2)
            receiver.close()

    def test_either_failed_role_stops_slow_peer(self):
        for role in ('Bot', 'WebUI'):
            with self.subTest(role=role):
                result = self.run_launcher(('WebUI', 'Bot'), role)
                self.assertEqual(result['code'], 7)
                peer = 'WebUI' if role == 'Bot' else 'Bot'
                self.assertEqual(result['exitcodes'][peer], -signal.SIGTERM)
                self.assertIn(f'Service {role} exited unexpectedly with code 7',
                              result['log'])

    def test_single_enabled_role_is_supervised(self):
        for role in ('Bot', 'WebUI'):
            with self.subTest(role=role):
                result = self.run_launcher((role,), role)
                self.assertEqual(result['code'], 7)
                self.assertIn(f'Service {role} exited unexpectedly', result['log'])

    def test_unexpected_normal_return_is_failure(self):
        for enabled, role in ((('WebUI', 'Bot'), 'Bot'),
                              (('WebUI', 'Bot'), 'WebUI'),
                              (('Bot',), 'Bot'), (('WebUI',), 'WebUI')):
            with self.subTest(enabled=enabled, role=role):
                result = self.run_launcher(enabled, role, code=0)
                self.assertEqual(result['code'], 1)
                self.assertIn('exited unexpectedly with code 0', result['log'])

    def test_shutdown_during_start_finishes_start_and_reaps_first_child(self):
        for sig in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signal=sig), patch.dict(os.environ, {
                'WEBUI_ENABLED': 'true', 'BOT_ENABLED': 'true',
            }), patch.object(launcher, 'Process') as create, patch.object(
                launcher, 'wait', side_effect=AssertionError('Unexpected wait')
            ):
                child = create.return_value
                child.pid = None
                child.is_alive.side_effect = [True, False, False]

                def start():
                    # The parent can receive a signal before start publishes the PID.
                    signal.getsignal(sig)(sig, None)
                    child.pid = 123

                child.start.side_effect = start
                previous = signal.getsignal(sig)
                launcher.main_launcher()
                self.assertIs(signal.getsignal(sig), previous)
                create.assert_called_once()
                child.terminate.assert_called_once_with()
                child.join.assert_called_once_with(timeout=5)
                child.kill.assert_not_called()

    def test_deliberate_signals_stop_and_reap_children(self):
        for sig in (signal.SIGTERM, signal.SIGINT):
            for enabled in (('WebUI', 'Bot'), ('Bot',), ('WebUI',)):
                with self.subTest(signal=sig, enabled=enabled):
                    result = self.run_launcher(enabled, shutdown_signal=sig)
                    self.assertEqual(result['code'], 0)
                    self.assertIn('Received shutdown signal', result['log'])

    def test_peer_ignoring_termination_is_killed(self):
        result = self.run_launcher(('WebUI', 'Bot'), 'Bot', stubborn=True)
        self.assertEqual(result['code'], 7)
        self.assertEqual(result['exitcodes']['WebUI'], -signal.SIGKILL)
        self.assertIn('Killing service WebUI', result['log'])

    def test_no_enabled_services_returns(self):
        result = self.run_launcher(())
        self.assertEqual(result['code'], 0)


if __name__ == '__main__':
    unittest.main()
