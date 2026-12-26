"""Manage the current user's Codex Team Sync launch registration."""

from contextlib import suppress
import os
from pathlib import Path, PureWindowsPath
import subprocess
import sys
import tempfile


class AutostartError(RuntimeError):
    """The current user's launch registration could not be managed."""


_SERVICE = "codex-team-sync.service"
_TIMER = "codex-team-sync.timer"
_LABEL = "Codex Team Sync"
_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def _script(home: Path) -> Path:
    return home / "codex-team" / "team.py"


def _systemd_quote(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
        .replace("\r", "\\r").replace("\n", "\\n").replace("\t", "\\t")
    )
    return f'"{escaped}"'


def _unit_directory() -> Path:
    config = Path(os.environ.get("XDG_CONFIG_HOME", ""))
    if not config.is_absolute():
        config = Path.home() / ".config"
    return config / "systemd" / "user"


def _owner(home: Path) -> str:
    return f"# {_LABEL} owned by {_systemd_quote(str(_script(home)))}\n"


def _units(home: Path) -> dict[str, str]:
    executable = _systemd_quote(":" + sys.executable)
    script = _systemd_quote(str(_script(home)))
    owner = _owner(home)
    return {
        _SERVICE: (
            f"{owner}[Unit]\nDescription={_LABEL}\n\n"
            f"[Service]\nType=oneshot\nExecStart={executable} -I -B {script} background\n"
        ),
        _TIMER: (
            f"{owner}[Unit]\nDescription={_LABEL}\n\n"
            f"[Timer]\nOnActiveSec=1s\nOnUnitInactiveSec=15s\nAccuracySec=1s\nUnit={_SERVICE}\n\n"
            "[Install]\nWantedBy=timers.target\n"
        ),
    }


def _read_unit(path: Path, home: Path, *, strict: bool = True) -> str | None:
    if path.is_symlink() or (path.exists() and not path.is_file()):
        current = ""
    else:
        try:
            current = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except UnicodeError:
            current = ""
    if current.startswith(_owner(home)):
        return current
    if strict:
        raise AutostartError(f"Файл пользовательского systemd уже занят: {path}")
    return None


def _systemctl(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    try:
        result = subprocess.run(
            ["systemctl", "--user", *args], capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise AutostartError(f"Пользовательский systemd недоступен: {error}") from error
    if check and result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        raise AutostartError(f"Ошибка пользовательского systemd ({args[0]}): {detail}")
    return result


def _write_unit(path: Path, content: str, *, replace: bool) -> None:
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False,
    ) as file:
        temporary = Path(file.name)
        try:
            file.write(content)
            file.close()
            if replace:
                temporary.replace(path)
            else:
                os.link(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def _unit_source(name: str) -> str:
    result = _systemctl("show", "--property=FragmentPath", "--value", name, check=False)
    return result.stdout.rstrip("\n")


def _verify_unit_source(path: Path, *, allow_missing: bool = False) -> None:
    source = _unit_source(path.name)
    if not source and allow_missing:
        return
    if not source or Path(source).resolve() != path.resolve():
        raise AutostartError(f"Пользовательский systemd не использует ожидаемый файл: {path}")


def _timer_link_exists(directory: Path) -> bool:
    link = directory / "timers.target.wants" / _TIMER
    if link.is_symlink() and link.resolve() == (directory / _TIMER).resolve():
        return True
    if link.is_symlink() or link.exists():
        raise AutostartError(f"Ссылка пользовательского таймера systemd уже занята: {link}")
    return False


def _linux_enable(home: Path) -> None:
    directory = _unit_directory()
    units = _units(home)
    previous = {name: _read_unit(directory / name, home) for name in units}
    linked = _timer_link_exists(directory)
    _systemctl("show", "--property=Version")
    for name in units:
        _verify_unit_source(directory / name, allow_missing=True)
    directory.mkdir(parents=True, exist_ok=True)
    changed = []
    try:
        for name, content in units.items():
            if previous[name] != content:
                _write_unit(directory / name, content, replace=previous[name] is not None)
                changed.append(name)
        _systemctl("daemon-reload")
        for name in units:
            _verify_unit_source(directory / name)
        _systemctl("enable", "--now", _TIMER)
    except (AutostartError, OSError):
        with suppress(AutostartError):
            if not linked and _timer_link_exists(directory):
                _verify_unit_source(directory / _TIMER)
                _systemctl("disable", "--now", _TIMER)
        for name in changed:
            if previous[name] is None:
                (directory / name).unlink(missing_ok=True)
            else:
                _write_unit(directory / name, previous[name], replace=True)
        if changed:
            with suppress(AutostartError):
                _systemctl("daemon-reload")
        raise


def _linux_disable(home: Path) -> None:
    directory = _unit_directory()
    timer = _read_unit(directory / _TIMER, home)
    service = _read_unit(directory / _SERVICE, home)
    if timer is not None:
        _timer_link_exists(directory)
        _verify_unit_source(directory / _TIMER)
    if service is not None:
        _verify_unit_source(directory / _SERVICE)
    if timer is not None:
        _systemctl("disable", "--now", _TIMER)
    if service is not None:
        _systemctl("stop", _SERVICE)
    if timer is not None or service is not None:
        for name, content in ((_TIMER, timer), (_SERVICE, service)):
            if content is not None:
                (directory / name).unlink(missing_ok=True)
        _systemctl("daemon-reload")


def _linux_enabled(home: Path) -> bool:
    directory = _unit_directory()
    if any(_read_unit(directory / name, home, strict=False) is None for name in (_TIMER, _SERVICE)):
        return False
    result = _systemctl("is-enabled", _TIMER, check=False)
    if result.returncode and not result.stdout.strip():
        raise AutostartError(f"Ошибка пользовательского systemd (is-enabled): {result.stderr.strip()}")
    return result.returncode == 0 and result.stdout.strip() == "enabled"


def _windows_args(home: Path) -> list[str]:
    return ["-I", "-B", str(_script(home)), "watch"]


def _windows_owned(command: str, home: Path) -> bool:
    suffix = " " + subprocess.list2cmdline(_windows_args(home))
    if not command.endswith(suffix):
        return False
    argument = command[:-len(suffix)]
    executable = PureWindowsPath(argument.strip('"'))
    return (
        executable.is_absolute()
        and executable.name.lower() == "pythonw.exe"
        and argument == subprocess.list2cmdline([str(executable)])
    )


def _windows_entry(registry, key, home: Path, *, strict: bool = True) -> str | None:
    try:
        command, entry_type = registry.QueryValueEx(key, _LABEL)
    except FileNotFoundError:
        return None
    if entry_type == registry.REG_SZ and _windows_owned(command, home):
        return command
    if strict:
        raise AutostartError(f"Запись автозапуска Windows уже занята: {_LABEL}")
    return None


def _windows_enable(home: Path) -> None:
    import winreg

    executable = Path(sys.executable).with_name("pythonw.exe")
    if not executable.is_file():
        raise AutostartError(f"Не найден интерпретатор без консольного окна: {executable}")
    command = subprocess.list2cmdline([str(executable), *_windows_args(home)])
    if len(command.encode("utf-16-le")) // 2 > 260:
        raise AutostartError("Команда превышает лимит автозапуска Windows в 260 символов.")
    access = winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, _RUN_KEY, access=access) as key:
        if _windows_entry(winreg, key, home) != command:
            winreg.SetValueEx(key, _LABEL, 0, winreg.REG_SZ, command)


def _windows_check(home: Path, *, remove: bool = False) -> bool:
    import winreg

    access = winreg.KEY_QUERY_VALUE | (winreg.KEY_SET_VALUE if remove else 0)
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY, access=access) as key:
            if _windows_entry(winreg, key, home, strict=remove) is None:
                return False
            if remove:
                winreg.DeleteValue(key, _LABEL)
            return True
    except FileNotFoundError:
        return False


def enable(home: Path) -> None:
    """Register a background launch for the current user."""
    try:
        if sys.platform == "win32":
            _windows_enable(home)
        elif sys.platform == "linux":
            _linux_enable(home)
        else:
            raise AutostartError(f"Автозапуск недоступен на платформе {sys.platform}.")
    except OSError as error:
        raise AutostartError(f"Не удалось включить автозапуск: {error}") from error


def disable(home: Path) -> None:
    """Remove an existing launch registration owned by this installation."""
    try:
        if sys.platform == "win32":
            _windows_check(home, remove=True)
        elif sys.platform == "linux":
            _linux_disable(home)
    except OSError as error:
        raise AutostartError(f"Не удалось отключить автозапуск: {error}") from error


def enabled(home: Path) -> bool:
    """Return whether the current user has enabled this installation's launch."""
    try:
        if sys.platform == "win32":
            return _windows_check(home)
        if sys.platform == "linux":
            return _linux_enabled(home)
        return False
    except OSError as error:
        raise AutostartError(f"Не удалось проверить автозапуск: {error}") from error
