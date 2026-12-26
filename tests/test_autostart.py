from pathlib import Path, PureWindowsPath
import os
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import autostart


@unittest.skipIf(os.name == "nt", "systemd tests use POSIX paths")
class LinuxAutostartTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.home = Path(temporary) / 'Код и $OPS 50% "новый" \\ рабочий'
        self.directory = Path(temporary) / "config" / "systemd" / "user"
        self.calls = self.enterContext(patch.object(autostart.subprocess, "run", side_effect=self.systemctl))
        self.enterContext(patch.object(autostart.sys, "platform", "linux"))
        self.enterContext(patch.dict(autostart.os.environ, {"XDG_CONFIG_HOME": str(self.directory.parent.parent)}))
        self.state = "disabled"
        self.failure = None
        self.sources = {}

    def systemctl(self, command, **kwargs):
        verb = command[2]
        output = ""
        if verb == self.failure:
            if verb == "enable":
                link = self.directory / "timers.target.wants" / autostart._TIMER
                link.parent.mkdir(exist_ok=True)
                link.symlink_to(self.directory / autostart._TIMER)
            return subprocess.CompletedProcess(command, 1, "", "test failure")
        if verb == "show" and "--value" in command:
            path = self.directory / command[-1]
            output = self.sources.get(path.name, str(path) + "\n" if path.exists() else "")
        elif verb == "enable":
            self.state = "enabled"
        elif verb == "disable":
            self.state = "disabled"
            link = self.directory / "timers.target.wants" / autostart._TIMER
            link.unlink(missing_ok=True)
        elif verb == "is-enabled":
            return subprocess.CompletedProcess(command, self.state != "enabled", self.state + "\n", "")
        return subprocess.CompletedProcess(command, 0, output, "")

    def test_enable_and_disable_user_timer(self):
        self.assertFalse(autostart.enabled(self.home))
        with patch.object(autostart.sys, "executable", '/п уть/py%$"thon'):
            autostart.enable(self.home)
        self.assertTrue(autostart.enabled(self.home))
        service = (self.directory / autostart._SERVICE).read_text()
        timer = (self.directory / autostart._TIMER).read_text()
        self.assertIn('ExecStart=":/п уть/py%%$\\"thon" -I -B "', service)
        self.assertIn('Код и $OPS 50%% \\"новый\\" \\\\ рабочий/codex-team/team.py" background', service)
        self.assertIn("Type=oneshot\n", service)
        self.assertIn("OnActiveSec=1s\nOnUnitInactiveSec=15s\n", timer)
        self.assertIn("WantedBy=timers.target\n", timer)
        autostart.disable(self.home)
        autostart.disable(self.home)
        self.assertFalse(autostart.enabled(self.home))
        self.assertEqual(list(self.directory.iterdir()), [])
        commands = [call.args[0] for call in self.calls.call_args_list]
        self.assertTrue(all(command[:2] == ["systemctl", "--user"] for command in commands))
        self.assertIn(["systemctl", "--user", "enable", "--now", autostart._TIMER], commands)
        self.assertIn(["systemctl", "--user", "disable", "--now", autostart._TIMER], commands)
        self.assertIn(["systemctl", "--user", "stop", autostart._SERVICE], commands)

    def test_conflicting_file_is_preserved(self):
        self.directory.mkdir(parents=True)
        path = self.directory / autostart._TIMER
        path.write_text("unrelated")
        for operation in (autostart.enable, autostart.disable):
            with self.assertRaisesRegex(autostart.AutostartError, "уже занят"):
                operation(self.home)
        self.assertFalse(autostart.enabled(self.home))
        self.assertEqual(path.read_text(), "unrelated")
        self.calls.assert_not_called()

    def test_conflicting_loaded_unit_is_preserved(self):
        self.sources[autostart._SERVICE] = "/usr/lib/systemd/user/codex-team-sync.service\n"
        with self.assertRaisesRegex(autostart.AutostartError, "не использует ожидаемый файл"):
            autostart.enable(self.home)
        self.assertFalse(self.directory.exists())

    def test_conflicting_timer_link_is_preserved(self):
        link = self.directory / "timers.target.wants" / autostart._TIMER
        link.parent.mkdir(parents=True)
        link.symlink_to("/unrelated.timer")
        with self.assertRaisesRegex(autostart.AutostartError, "уже занята"):
            autostart.enable(self.home)
        self.assertEqual(link.readlink(), Path("/unrelated.timer"))
        self.calls.assert_not_called()

    def test_unavailable_manager_does_not_write_units(self):
        self.calls.side_effect = FileNotFoundError("systemctl")
        with self.assertRaisesRegex(autostart.AutostartError, "systemd недоступен"):
            autostart.enable(self.home)
        self.assertFalse(self.directory.exists())

    def test_failed_activation_removes_created_registration(self):
        self.failure = "enable"
        with self.assertRaisesRegex(autostart.AutostartError, "test failure"):
            autostart.enable(self.home)
        self.assertEqual(list(self.directory.rglob("codex-team-sync.*")), [])
        self.assertFalse(autostart.enabled(self.home))


class WindowsPath(PureWindowsPath):
    def is_file(self):
        return self.name == "pythonw.exe"


class WindowsAutostartTests(unittest.TestCase):
    def setUp(self):
        self.home = WindowsPath(r"C:\Профили\Codex 50% $данные")
        self.executable = r"C:\Мой Python\python.exe"
        self.values = {"Other Application": ("other", 1)}
        self.key = MagicMock()
        self.registry = SimpleNamespace(
            HKEY_CURRENT_USER=101, KEY_QUERY_VALUE=1, KEY_SET_VALUE=2, REG_SZ=1,
            QueryValueEx=MagicMock(side_effect=self.query),
            CreateKeyEx=MagicMock(return_value=self.key),
            OpenKey=MagicMock(return_value=self.key),
            SetValueEx=MagicMock(side_effect=self.set_value),
            DeleteValue=MagicMock(side_effect=lambda key, name: self.values.pop(name)),
        )
        self.enterContext(patch.dict(autostart.sys.modules, {"winreg": self.registry}))
        self.enterContext(patch.object(autostart.sys, "platform", "win32"))
        self.enterContext(patch.object(autostart.sys, "executable", self.executable))
        self.enterContext(patch.object(autostart, "Path", WindowsPath))

    def query(self, key, name):
        if name not in self.values:
            raise FileNotFoundError(name)
        return self.values[name]

    def set_value(self, key, name, unused, entry_type, command):
        self.values[name] = (command, entry_type)

    def test_registers_pythonw_and_removes_only_own_value(self):
        self.assertFalse(autostart.enabled(self.home))
        autostart.enable(self.home)
        autostart.enable(self.home)
        self.registry.SetValueEx.assert_called_once()
        command, entry_type = self.values["Codex Team Sync"]
        self.assertEqual(entry_type, self.registry.REG_SZ)
        self.assertEqual(
            command,
            r'"C:\Мой Python\pythonw.exe" -I -B "C:\Профили\Codex 50% $данные\codex-team\team.py" watch',
        )
        self.assertTrue(autostart.enabled(self.home))
        self.assertFalse(autostart.enabled(self.home.parent))
        with patch.object(autostart.sys, "executable", r"C:\PythonNew\python.exe"):
            autostart.disable(self.home)
        autostart.disable(self.home)
        self.assertFalse(autostart.enabled(self.home))
        self.assertEqual(self.values, {"Other Application": ("other", 1)})

    def test_foreign_registration_is_preserved(self):
        self.values["Codex Team Sync"] = (r"C:\Other\application.exe", 1)
        for operation in (autostart.enable, autostart.disable):
            with self.assertRaisesRegex(autostart.AutostartError, "уже занята"):
                operation(self.home)
        self.assertFalse(autostart.enabled(self.home))
        self.registry.SetValueEx.assert_not_called()
        self.registry.DeleteValue.assert_not_called()
