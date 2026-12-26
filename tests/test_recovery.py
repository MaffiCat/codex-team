import json
import os
import sys
from pathlib import Path, PureWindowsPath
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

import recovery as m


def uid():
    return str(uuid4())


class FakeRpc:
    def __init__(self):
        self.thread_id = uid()
        self.turn_id = uid()
        self.cwd = '/trusted/test'
        self.turn = {'id': self.turn_id, 'items': [], 'itemsView': 'notLoaded', 'status': 'failed',
                     'completedAt': 120, 'error': {'codexErrorInfo': 'usageLimitExceeded'}}
        self.thread = {'id': self.thread_id, 'cwd': self.cwd, 'updatedAt': 120,
                       'originator': 'Codex Desktop', 'source': 'vscode', 'ephemeral': False,
                       'modelProvider': 'openai', 'model': 'model', 'status': {'type': 'notLoaded'}}
        self.queue = []
        self.ordinary = True
        self.percent = 20
        self.blocked = None
        self.calls = []
        self.params = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def request(self, method, params):
        self.calls.append(method)
        self.params.append(params)
        if method == 'thread/list':
            return {'data': [self.thread], 'nextCursor': None}
        if method == 'thread/read':
            return {'thread': self.thread}
        if method == 'thread/turns/list':
            return {'data': [self.turn]}
        if method == 'thread/queue/list':
            return {'data': list(self.queue), 'nextCursor': None}
        if method == 'thread/queue/delete':
            self.queue = [x for x in self.queue if x['id'] != params['queuedSubmissionId']]
            return {"deleted": True}
        if method == 'account/rateLimits/read':
            return {'ordinaryUsageAllowed': self.ordinary, 'rateLimitsByLimitId': {'codex': {
                'spendControlReached': False, 'individualLimit': None, 'rateLimitReachedType': self.blocked,
                'primary': {'resetsAt': 99999, 'windowDurationMins': 300, 'usedPercent': self.percent},
                'secondary': {'resetsAt': 999999, 'windowDurationMins': 10080, 'usedPercent': 25},
            }}}
        raise AssertionError(method)


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.rpc = FakeRpc()
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(Path, 'home', return_value=self.base))
        self.home = self.base / 'Профиль 50% & данные'
        self.root = self.home / 'codex-team'
        self.root.mkdir(parents=True)
        self.project = self.base / 'Мой проект'
        self.project.mkdir()
        self.rpc.cwd = str(self.project)
        self.rpc.thread['cwd'] = self.rpc.cwd
        self.config = self.home / 'config.toml'
        self.config.write_text(f'[projects.{json.dumps(self.rpc.cwd, ensure_ascii=False)}]\ntrust_level="trusted"\n',
                               encoding='utf-8')
        self.projects = [self.rpc.cwd]
        self.state = m.initial_state()
        self.state.update(enabled=True, enabled_at=100)
        self.thread_id = self.rpc.thread_id
        self.save_count = 0
        self.codex = self.home / 'codex.exe'

    def save(self):
        self.save_count += 1

    def discover(self, now=150):
        m.discover(self.rpc, self.state, self.projects, lambda: now)
        return self.state['threads'].get(self.thread_id)

    def dispatch(self, command, now=150):
        row = self.discover(now)
        with patch.object(m, 'desktop_running', return_value=True), patch.object(m, 'chatgpt_login', return_value=True):
            return m.desktop_dispatch(self.rpc, self.codex, self.home, self.thread_id, row,
                                      self.projects, self.state, self.save, lambda: now,
                                      command=command, sleep=lambda _: None)

    def test_latest_future_failure_only(self):
        self.rpc.turn['completedAt'] = 99
        self.assertIsNone(self.discover())
        self.rpc.turn.update(completedAt=120, status='interrupted')
        self.assertIsNone(self.discover())
        self.rpc.turn['status'] = 'failed'
        self.rpc.turn['error'] = {'codexErrorInfo': 'rateLimitExceeded'}
        self.assertIsNone(self.discover())
        self.rpc.turn['error'] = {'codexErrorInfo': 'usageLimitExceeded'}
        self.assertEqual(self.discover()['status'], 'waiting-quota')

    def test_same_second_update_and_clock_progress_not_cached(self):
        self.rpc.turn['completedAt'] = 151
        self.assertIsNone(self.discover(150))
        self.assertIsNotNone(self.discover(151))
        self.rpc.turn.update(id=uid(), status='completed')
        self.assertEqual(self.discover(151)['status'], 'superseded')
        self.rpc.turn.update(id=uid(), status='failed')  # updatedAt still exactly 120
        self.assertEqual(self.discover(151)['status'], 'waiting-quota')

    def test_child_other_origin_and_untrusted_are_excluded(self):
        self.rpc.thread['parentThreadId'] = uid()
        self.assertIsNone(self.discover())
        self.rpc.thread.pop('parentThreadId')
        self.rpc.thread['originator'] = 'Codex CLI'
        self.assertIsNone(self.discover())
        self.rpc.thread['originator'] = 'Codex Desktop'
        self.rpc.thread['cwd'] = str(self.base / 'elsewhere')
        self.assertIsNone(self.discover())

    def test_quota_requires_positive_backend_permission_and_windows(self):
        self.assertTrue(m.rate_snapshot(self.rpc, 150))
        self.rpc.ordinary = False
        self.assertFalse(m.rate_snapshot(self.rpc, 150))
        self.rpc.ordinary = True
        self.rpc.percent = 100
        self.assertFalse(m.rate_snapshot(self.rpc, 150))
        self.rpc.percent = 1
        self.rpc.blocked = 'rate_limit_reached'
        self.assertFalse(m.rate_snapshot(self.rpc, 150))
        self.rpc.blocked = None
        self.assertTrue(m.rate_snapshot(self.rpc, 150))
        self.assertFalse(m.rate_snapshot(self.rpc, 100000))

    def test_queued_receipt_and_durable_no_duplicate(self):
        queued = uid()
        def command(args, options, **kwargs):
            self.assertEqual(self.state['threads'][self.thread_id]['status'], 'attempted')
            self.assertIn(self.rpc.turn_id, self.state['retired'])
            self.assertNotIn('--resume', args)
            self.assertIn(self.rpc.turn_id, args[-1])
            self.assertGreater(self.save_count, 0)
            return subprocess.CompletedProcess(args, 0, f'Queued message {queued} for thread {self.thread_id}.\n', '')
        self.assertTrue(self.dispatch(command))
        row = self.discover()
        self.assertEqual(row['status'], 'queued')
        self.assertEqual(row['queued_id'], queued)

    def test_preexisting_user_queue_blocks(self):
        self.rpc.queue = [{'id': uid(), 'input': [{'type': 'text', 'text': 'user input'}]}]
        self.assertFalse(self.dispatch(lambda *_a, **_kw: self.fail('unexpected queue')))
        self.assertEqual(self.state['threads'][self.thread_id]['status'], 'waiting-quota')

    def test_newer_turn_blocks_dispatch(self):
        row = self.discover()
        self.rpc.turn.update(id=uid(), status='inProgress')
        self.assertFalse(m.desktop_dispatch(self.rpc, self.codex, self.home, self.thread_id, row,
                                            self.projects, self.state, self.save, lambda: 160,
                                            command=lambda *_a, **_kw: self.fail('unexpected queue')))

    def test_second_quota_check_blocks(self):
        self.rpc.ordinary = False
        self.assertFalse(self.dispatch(lambda *_a, **_kw: self.fail('unexpected queue')))

    def test_timeout_retracts_only_own_exact_marker(self):
        unrelated = uid()
        ours = uid()
        def command(args, options, **kwargs):
            self.rpc.queue = [{'id': unrelated, 'input': [{'type': 'text', 'text': 'other message'}]},
                              {'id': ours, 'input': [{'type': 'text', 'text': args[-1]}]}]
            raise subprocess.TimeoutExpired(args, 30)
        self.assertFalse(self.dispatch(command))
        self.assertEqual([x['id'] for x in self.rpc.queue], [unrelated])
        self.assertEqual(self.state['threads'][self.thread_id]['status'], 'queue-retracted')

    def test_crash_reconciliation_retracts_unconsumed_owned_queue(self):
        row = self.discover()
        row.update(status='attempted', marker=uid(), attempted_at=140)
        item = uid()
        self.rpc.queue = [{'id': item, 'input': [{'type': 'text', 'text': m.recovery_prompt(row)}]}]
        m.retract_stale(self.rpc, self.state, self.projects, self.save, 160)
        self.assertEqual(self.rpc.queue, [])
        self.assertEqual(row['status'], 'queue-retracted')

    def test_queue_not_consumed_is_retracted(self):
        queued = uid()
        def command(args, options, **kwargs):
            self.rpc.queue = [{'id': queued, 'input': [{'type': 'text', 'text': args[-1]}]}]
            return subprocess.CompletedProcess(args, 0, f'Queued message {queued} for thread {self.thread_id}.\n', '')
        self.assertFalse(self.dispatch(command))
        self.assertEqual(self.rpc.queue, [])
        self.assertEqual(self.state['threads'][self.thread_id]['status'], 'queue-retracted')

    def test_cancelled_turn_never_reappears(self):
        row = self.discover()
        row['status'] = 'cancelled'
        m.reconcile(self.state)
        self.rpc.turn.update(id=uid(), status='failed')
        self.discover()
        self.rpc.turn['id'] = row['turn']
        self.assertEqual(self.discover()['status'], 'superseded')

    def test_cleanup_refusal_is_not_success(self):
        row = self.discover()
        row.update(status='attempted', marker=uid(), attempted_at=140)
        self.rpc.queue = [{'id': uid(), 'input': [{'type': 'text', 'text': m.recovery_prompt(row)}]}]
        original = self.rpc.request
        def refused(method, params):
            if method == 'thread/queue/delete':
                return {'deleted': False}
            return original(method, params)
        with patch.object(self.rpc, 'request', side_effect=refused):
            self.assertFalse(m.retract_stale(self.rpc, self.state, self.projects, self.save, 160, force=True))
        self.assertEqual(row['status'], 'uncertain')

    def test_cleanup_absent_receipt_is_not_success(self):
        row = self.discover()
        row.update(status='attempted', marker=uid(), attempted_at=140)
        self.assertFalse(m.retract_stale(self.rpc, self.state, self.projects, self.save, 160, force=True))
        self.assertEqual(row['status'], 'uncertain')

    def test_login_requires_chatgpt(self):
        for status, expected in [('Logged in using ChatGPT', True), ('Logged in using an API key', False)]:
            self.assertEqual(m.chatgpt_login(self.codex, self.home, command=lambda *_a, **_kw:
                subprocess.CompletedProcess([], 0, '', status)), expected)

    def test_atomic_private_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'state.json'
            m.atomic_json(path, self.state)
            self.assertEqual(json.loads(path.read_text()), self.state)
            if os.name != 'nt':
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_trust_checked_again_after_quota_read(self):
        def revoke(*args, **kwargs):
            self.config.write_text('', encoding='utf-8')
            return True

        with patch.object(m, 'rate_snapshot', side_effect=revoke):
            self.assertFalse(self.dispatch(lambda *_a, **_kw: self.fail('unexpected queue')))
        self.assertEqual(self.state['attempts'], {})

    def test_edited_message_is_never_retracted(self):
        row = self.discover()
        row.update(status='queued', marker=uid(), queued_id=uid(), attempted_at=140)
        self.rpc.queue = [{'id': row['queued_id'], 'input': [{'type': 'text', 'text': 'edited'}]}]
        self.assertFalse(m.retract_stale(self.rpc, self.state, self.projects, self.save, 160, force=True))
        self.assertNotIn('thread/queue/delete', self.rpc.calls)
        self.assertEqual(row['status'], 'uncertain')

    def test_init_enable_disable_and_reenable_are_idempotent(self):
        m.initialize(self.home)
        m.initialize(self.home, True)
        self.assertFalse(m.status(self.home)['enabled'])
        with patch.object(m.time, 'time', return_value=100):
            m.enable(self.home)
        with patch.object(m.time, 'time', return_value=101):
            m.enable(self.home)
        self.assertEqual(m.load_json(self.root / 'recovery.json')['enabled_at'], 100)
        self.assertTrue(m.disable(self.home, self.codex))
        with patch.object(m.time, 'time', return_value=150):
            m.enable(self.home)
        self.assertEqual(m.load_json(self.root / 'recovery.json')['enabled_at'], 150)

    def test_disabled_or_busy_tick_does_not_start_server(self):
        m.initialize(self.home)
        with patch.object(m.registry, '_start') as start:
            self.assertEqual(m.tick(self.home, self.codex), 'disabled')
            m.enable(self.home)
            with m.state_lock(self.home):
                self.assertEqual(m.tick(self.home, self.codex), 'busy')
            start.assert_not_called()

    def test_tick_does_not_poll_quota_until_pending(self):
        with patch.object(m.time, 'time', return_value=100), patch.object(m, 'Rpc', return_value=self.rpc) as start:
            m.initialize(self.home, True)
            self.assertEqual(m.tick(self.home, self.codex), 'none')
            self.assertNotIn('account/rateLimits/read', self.rpc.calls)
            with patch.object(m.time, 'time', return_value=115):
                self.assertEqual(m.tick(self.home, self.codex), 'none')
                self.assertEqual(start.call_count, 1)
            with patch.object(m.time, 'time', return_value=160), patch.object(m, 'desktop_running', return_value=False):
                self.assertEqual(m.tick(self.home, self.codex), 'waiting-desktop=1')
                self.assertEqual(start.call_count, 2)
                self.assertEqual(m.load_json(self.root / 'recovery.json')['next_scan'], 175)
                self.assertNotIn('account/rateLimits/read', self.rpc.calls)

    def test_cycle_waits_for_chatgpt_then_queues_once_after_quota_recovers(self):
        self.rpc.thread.update(preview='private preview', name='private name')
        self.rpc.turn['error']['message'] = 'private error'
        self.rpc.ordinary = False
        with patch.object(m.time, 'time', return_value=100):
            m.initialize(self.home, True)
        with (patch.object(m, 'Rpc', return_value=self.rpc),
              patch.object(m, 'desktop_running', return_value=True),
              patch.object(m, 'chatgpt_login', return_value=False) as login,
              patch.object(m, 'run_cli') as submit):
            with patch.object(m.time, 'time', return_value=150):
                self.assertEqual(m.tick(self.home, self.codex), 'waiting-quota=1')
                self.assertNotIn('account/rateLimits/read', self.rpc.calls)
            login.return_value = True
            with patch.object(m.time, 'time', return_value=165):
                self.assertEqual(m.tick(self.home, self.codex), 'waiting-quota=1')
                submit.assert_not_called()
            self.rpc.ordinary = True
            submit.return_value = subprocess.CompletedProcess(
                [], 0, f'Queued message {uid()} for thread {self.thread_id}.\n', '')
            with patch.object(m.time, 'time', return_value=180):
                self.assertEqual(m.tick(self.home, self.codex), 'queued=1')
            self.assertEqual(self.rpc.calls.count('account/rateLimits/read'), 3)
            with patch.object(m.time, 'time', return_value=241):
                self.assertEqual(m.tick(self.home, self.codex), 'queued=1')
            submit.assert_called_once()
            self.assertNotIn('private', (self.root / 'recovery.json').read_text(encoding='utf-8'))
            self.assertNotIn('account/read', self.rpc.calls)
            self.assertNotIn('turn/start', self.rpc.calls)
            self.assertNotIn('thread/resume', self.rpc.calls)
            self.assertEqual(m.status(self.home)['threads'][self.thread_id], {'status': 'queued', 'completed': 120})

    def test_crash_after_delivery_before_receipt_survives_restart(self):
        def stop_after_write(args, options, timeout):
            self.rpc.queue = [{'id': uid(), 'input': [{'type': 'text', 'text': args[-1]}]}]
            raise KeyboardInterrupt

        with patch.object(m.time, 'time', return_value=100):
            m.initialize(self.home, True)
        with (patch.object(m, 'Rpc', return_value=self.rpc),
              patch.object(m, 'desktop_running', return_value=True),
              patch.object(m, 'chatgpt_login', return_value=True),
              patch.object(m, 'run_cli', side_effect=stop_after_write) as submit):
            with patch.object(m.time, 'time', return_value=150), self.assertRaises(KeyboardInterrupt):
                m.tick(self.home, self.codex)
            self.assertEqual(m.status(self.home)['threads'][self.thread_id]['status'], 'attempted')
            with patch.object(m.time, 'time', return_value=180):
                self.assertEqual(m.tick(self.home, self.codex), 'queue-retracted=1')
            self.assertEqual(self.rpc.queue, [])
            submit.assert_called_once()

    def test_disable_reports_unknown_result_and_does_not_reenable(self):
        row = self.discover()
        row.update(status='attempted', marker=uid(), attempted_at=140)
        m.atomic_json(self.root / 'recovery.json', self.state)
        with patch.object(m, 'Rpc', return_value=self.rpc), patch.object(m.time, 'time', return_value=200):
            self.assertFalse(m.disable(self.home, self.codex))
            self.assertFalse(m.status(self.home)['enabled'])
            self.assertFalse(m.cancel(self.home, self.codex, self.thread_id))
            self.assertEqual(m.status(self.home)['threads'][self.thread_id]['status'], 'uncertain')

    def test_disable_verifies_absence_without_claiming_delivery_or_retrying(self):
        row = self.discover()
        row.update(status='attempted', marker=uid(), attempted_at=140)
        m.atomic_json(self.root / 'recovery.json', self.state)
        with patch.object(m, 'Rpc', return_value=self.rpc), patch.object(m, 'run_cli') as submit:
            with patch.object(m.time, 'time', return_value=259):
                self.assertFalse(m.disable(self.home, self.codex))
            with patch.object(m.time, 'time', return_value=260):
                self.assertTrue(m.disable(self.home, self.codex))
                self.assertFalse(m.cancel(self.home, self.codex, self.thread_id))
            state = m.load_json(self.root / 'recovery.json')
            self.assertFalse(state['enabled'])
            self.assertIn(self.rpc.turn_id, state['retired'])
            self.assertEqual(state['threads'][self.thread_id]['status'], 'uncertain')
            self.assertNotIn('thread/queue/delete', self.rpc.calls)
            self.assertEqual(m.tick(self.home, self.codex), 'disabled')
            submit.assert_not_called()

    def test_disable_rechecks_uncertain_even_with_old_cleanup_flag(self):
        row = self.discover()
        row.update(status='uncertain', marker=uid(), attempted_at=140, cleanup_checked=True)
        m.atomic_json(self.root / 'recovery.json', self.state)
        with patch.object(m, 'Rpc', return_value=self.rpc), patch.object(m.time, 'time', return_value=300):
            with patch.object(self.rpc, 'request', side_effect=m.ProtocolError('RPC unavailable')):
                self.assertFalse(m.disable(self.home, self.codex))
            self.assertFalse(m.status(self.home)['enabled'])
            self.assertTrue(m.disable(self.home, self.codex))
            self.assertIn('thread/queue/list', self.rpc.calls)
            self.assertEqual(m.status(self.home)['threads'][self.thread_id]['status'], 'uncertain')

    def test_disable_missing_trust_cannot_authorize_removal(self):
        row = self.discover()
        row.update(status='uncertain', marker=uid(), attempted_at=140, cleanup_checked=True)
        m.atomic_json(self.root / 'recovery.json', self.state)
        self.config.write_text('', encoding='utf-8')
        with patch.object(m, 'Rpc', return_value=self.rpc) as start:
            self.assertFalse(m.disable(self.home, self.codex))
            self.assertFalse(m.status(self.home)['enabled'])
            start.assert_not_called()

    def test_cancelled_marker_is_persisted_after_newer_turn(self):
        self.discover()
        m.atomic_json(self.root / 'recovery.json', self.state)
        self.assertTrue(m.cancel(self.home, self.codex, self.thread_id))
        self.assertEqual(m.status(self.home)['threads'][self.thread_id]['status'], 'cancelled')
        with patch.object(m, 'Rpc', return_value=self.rpc), patch.object(m.time, 'time', return_value=200):
            self.assertEqual(m.tick(self.home, self.codex), 'cancelled=1')
        self.assertNotIn('account/rateLimits/read', self.rpc.calls)

    def test_new_quota_failure_cannot_create_a_retry_loop(self):
        self.state['attempts'][self.thread_id] = [130]
        with patch.object(m, 'Rpc', return_value=self.rpc):
            self.assertEqual(m.run_cycle(self.home, self.codex, self.state, self.save, lambda: 150),
                             'retry-cooldown=1')
            self.state['attempts'][self.thread_id] = [130, 430, 730]
            self.assertEqual(m.run_cycle(self.home, self.codex, self.state, self.save, lambda: 1100),
                             'retry-cooldown=1')
        self.assertNotIn('account/rateLimits/read', self.rpc.calls)

    def test_desktop_requires_matching_process_image_and_resources(self):
        image = self.base / 'Иное приложение.exe'
        image.touch()
        self.codex.touch()
        resources = self.base / 'resources'
        resources.mkdir()
        with patch.dict(os.environ, {'CODEX_TEAM_DESKTOP': str(image)}):
            self.assertFalse(m._desktop_image(image, self.codex))
            (resources / 'app.asar').touch()
            self.assertTrue(m._desktop_image(image, self.codex))
            self.assertFalse(m._desktop_image(image, image))
        with patch.dict(os.environ, {'CODEX_TEAM_DESKTOP': image.name}):
            self.assertFalse(m._desktop_image(image, self.codex))

    @unittest.skipUnless(os.name == 'nt', 'Windows process APIs are required')
    def test_windows_process_detection_checks_current_session_and_image(self):
        # Use the running test process to exercise the native Win32 enumeration and SID checks.
        with (patch.dict(os.environ, {'CODEX_TEAM_DESKTOP': sys.executable}),
              patch.object(m, '_desktop_image', side_effect=lambda image, _: image.samefile(sys.executable))):
            self.assertTrue(m.desktop_running(self.codex))
        with patch.dict(os.environ, {'CODEX_TEAM_DESKTOP': str(self.base / 'missing.exe')}):
            self.assertFalse(m.desktop_running(self.codex))

    def test_windows_shim_keeps_untrusted_paths_out_of_command_text(self):
        codex = PureWindowsPath(r'C:\Папка & 50% !\codex.cmd')
        home = PureWindowsPath(r'C:\Профиль')
        row = self.discover()
        row['marker'] = uid()
        prompt = m.recovery_prompt(row)
        with (patch.object(os, 'name', 'nt'),
              patch.object(m.registry, 'Path', PureWindowsPath),
              patch.dict(os.environ, {'SystemRoot': r'C:\Windows'})):
            command, options = m.queue_command(codex, home, self.thread_id, prompt)
            self.assertNotIn(str(codex), command)
            self.assertNotIn(prompt, command)
            self.assertIn('"%CODEX_TEAM_RECOVERY_TEXT%"', command)
            self.assertIn('/d /v:off /s /c', command)
            self.assertEqual(options['env']['CODEX_TEAM_RECOVERY_TEXT'], prompt)
            self.assertEqual(options['env']['CODEX_HOME'], str(home))
            with self.assertRaises(m.ProtocolError):
                m.queue_command(codex, home, self.thread_id, 'unsafe" & exit')

    @unittest.skipUnless(os.name == 'nt', 'Windows cmd.exe is required')
    def test_windows_real_cmd_shim_transports_generated_prompt_as_one_argument(self):
        shim = self.home / 'codex.cmd'
        script = self.home / 'fake.py'
        script.write_text('import sys, json\nprint(json.dumps(sys.argv[1:]))\n', encoding='utf-8')
        shim.write_text(f'@echo off\n"{sys.executable}" -I -B "%~dp0fake.py" %*\n', encoding='utf-8')
        row = self.discover()
        row['marker'] = uid()
        prompt = m.recovery_prompt(row)
        command, options = m.queue_command(shim, self.home, self.thread_id, prompt)
        result = m.run_cli(command, options, timeout=10)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout), ['queue', '--thread', self.thread_id, '--message', prompt])

    def test_fake_stdio_keeps_dialogue_text_out_of_state(self):
        server = """
import json, sys
for line in sys.stdin:
    message = json.loads(line)
    if 'id' not in message:
        continue
    if message['method'] == 'initialize':
        print(json.dumps({'method':'event', 'params':{'content':'private event'}}), flush=True)
        result = {}
    elif message['method'] == 'thread/list':
        result = {'data': [], 'nextCursor': None}
    else:
        sys.exit(1)
    print(json.dumps({'id':message['id'], 'result':result}), flush=True)
"""
        popen = subprocess.Popen
        def start(command, **options):
            self.assertEqual(options['env']['CODEX_HOME'], str(self.home))
            return popen([sys.executable, '-I', '-B', '-u', '-c', server], **options)

        m.initialize(self.home, True)
        with patch.object(m.registry.subprocess, 'Popen', side_effect=start):
            self.assertEqual(m.tick(self.home, self.codex), 'none')
        self.assertNotIn('private', (self.root / 'recovery.json').read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
