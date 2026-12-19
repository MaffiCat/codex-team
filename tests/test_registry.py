import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import registry


_FAKE_SERVER = '''
import json
import os
import sys
import time


def receive():
    return json.loads(sys.stdin.readline())


def send(message):
    print(json.dumps(message), flush=True)


def page(request, data, cursor=None):
    send({"id": request["id"], "result": {"data": data, "nextCursor": cursor}})


def thread(thread_id, cwd, updated_at):
    return {
        "id": thread_id, "cwd": cwd, "updatedAt": updated_at,
        "preview": "private preview", "turns": ["private message"],
    }


mode = sys.argv[1]
if mode == "timeout":
    time.sleep(20)

initialize = receive()
assert initialize["method"] == "initialize"
assert os.path.isabs(os.environ["CODEX_HOME"])
assert os.getcwd() == os.path.abspath(os.sep)

if mode == "early_exit":
    sys.exit(1)
send({"id": initialize["id"], "result": {}})
assert receive()["method"] == "initialized"

request = receive()
assert request["method"] == "thread/list"
assert request["params"] == {
    "archived": False, "limit": 100, "modelProviders": [],
    "sourceKinds": ["cli", "vscode", "appServer", "exec", "unknown"],
    "useStateDbOnly": True,
}
if mode == "error":
    print("private stderr", file=sys.stderr, flush=True)
    send({"id": request["id"], "error": {"message": "private response"}})
elif mode == "internal_log":
    print("private stdout", flush=True)
elif mode == "invalid_thread":
    page(request, [thread("not a UUID", "/sample/project", 10)])
elif mode == "invalid_timestamp":
    page(request, [thread("00000000-0000-4000-8000-000000000001", "/sample/project", True)])
else:
    send({"method": "example/notice", "params": {}})
    send({"id": 9999, "result": {}})
    page(request, [thread("00000000-0000-4000-8000-000000000001", "/пример/проект", 10)], "opaque token")
    next_request = receive()
    assert next_request["method"] == "thread/list"
    assert next_request["id"] != request["id"]
    assert next_request["params"] == {**request["params"], "cursor": "opaque token"}
    next_cursor = "opaque token" if mode == "repeated_cursor" else None
    page(next_request, [thread("00000000-0000-4000-8000-000000000002", "/sample/project", 20)], next_cursor)

assert not sys.stdin.read()
'''


class FetchThreadsTests(unittest.TestCase):
    def setUp(self):
        home_dir = self.enterContext(TemporaryDirectory())
        self.home = Path(home_dir)
        self.codex = str(self.home / "codex")
        self.real_popen = subprocess.Popen
        self.process = None

    def start_fake(self, mode):
        def popen(command, **options):
            if os.name == "nt" and Path(command[0]).name.lower() == "taskkill.exe":
                return self.real_popen(command, **options)
            self.assertEqual(command[:3], [self.codex, "app-server", "--stdio"])
            self.assertIn("project_root_markers=[]", command)
            self.assertEqual(options["env"]["CODEX_HOME"], str(self.home))
            if os.name == "nt":
                self.assertEqual(options["creationflags"], subprocess.CREATE_NO_WINDOW)
            self.process = self.real_popen([sys.executable, "-u", "-c", _FAKE_SERVER, mode], **options)
            return self.process

        return patch.object(registry.subprocess, "Popen", side_effect=popen)

    def test_paginates_and_returns_only_requested_metadata(self):
        with self.start_fake("success"):
            threads = registry.fetch_threads(self.codex, self.home)
        self.assertEqual(threads, [
            {"id": "00000000-0000-4000-8000-000000000001", "cwd": "/пример/проект", "updatedAt": 10},
            {"id": "00000000-0000-4000-8000-000000000002", "cwd": "/sample/project", "updatedAt": 20},
        ])
        self.assertEqual(self.process.poll(), 0)

    def test_sanitizes_rpc_and_protocol_errors(self):
        for mode, expected in (
            ("error", "отклонил запрос"),
            ("internal_log", "некорректный ответ"),
            ("invalid_thread", "некорректный ответ"),
            ("invalid_timestamp", "некорректный ответ"),
            ("repeated_cursor", "некорректный ответ"),
            ("early_exit", "закрыл соединение"),
        ):
            with self.subTest(mode=mode), self.start_fake(mode):
                with self.assertRaisesRegex(RuntimeError, expected) as caught:
                    registry.fetch_threads(self.codex, self.home)
                self.assertNotIn("private", str(caught.exception))
                self.assertIsNotNone(self.process.poll())

    def test_timeout_stops_process(self):
        start = time.monotonic()
        with self.start_fake("timeout"), self.assertRaisesRegex(RuntimeError, "Истекло время"):
            registry.fetch_threads(self.codex, self.home, timeout=0.1)
        self.assertLess(time.monotonic() - start, 5)
        self.assertIsNotNone(self.process.poll())

    @unittest.skipUnless(os.name == "nt", "Windows cmd.exe is required")
    def test_windows_shim_with_spaces_and_shell_characters_in_path(self):
        shim_dir = self.home / "spaced & %USERNAME% directory"
        shim_dir.mkdir()
        (shim_dir / "fake_rpc.py").write_text(_FAKE_SERVER, encoding="utf-8")
        shim = shim_dir / "codex.cmd"
        shim.write_text(f'@echo off\n"{sys.executable}" -u "%~dp0fake_rpc.py" success\n', encoding="utf-8")
        self.assertEqual(len(registry.fetch_threads(str(shim), self.home)), 2)

    def test_rejects_relative_paths_and_reports_launch_failure(self):
        with self.assertRaisesRegex(RuntimeError, "абсолютные пути"):
            registry.fetch_threads("codex", self.home)
        with self.assertRaisesRegex(RuntimeError, "абсолютные пути"):
            registry.fetch_threads(self.codex, Path("relative"))
        with patch.object(registry.subprocess, "Popen", side_effect=OSError("private executable")):
            with self.assertRaisesRegex(RuntimeError, "Не удалось запустить") as caught:
                registry.fetch_threads(self.codex, self.home)
        self.assertNotIn("private", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
