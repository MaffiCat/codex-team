"""Read thread metadata through the local Codex app-server."""

import json
import math
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path
from uuid import UUID


_LIST_PARAMS = {
    "archived": False,
    "limit": 100,
    "modelProviders": [],
    "sourceKinds": ["cli", "vscode", "appServer", "exec", "unknown"],
    "useStateDbOnly": True,
}
_PROTOCOL_ERROR = "Сервер Codex вернул некорректный ответ."


def cli_command(codex: Path, flags: list[str], home: Path):
    """Build argv for the native binary or npm shim. Only fixed flags and UUIDs."""
    env = {**os.environ, "CODEX_HOME": str(home)}
    if os.name == "nt" and codex.suffix.lower() == ".cmd":
        if any(c in str(codex) for c in '\r\n"') or any(
                not arg or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_.=[]" for c in arg)
                for arg in flags):
            raise ValueError("Недопустимый путь или аргумент Codex")
        # Windows os.environ is case-insensitive, its plain dict copy isn't.
        cmd = Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe"
        env["CODEX_TEAM_REGISTRY_CMD"] = str(codex)
        command = f'"{cmd}" /d /v:off /s /c ""%CODEX_TEAM_REGISTRY_CMD%" {" ".join(flags)}"'
        return command, {"env": env, "executable": str(cmd)}
    return [str(codex), *flags], {"env": env}


def _start(codex: Path, home: Path) -> subprocess.Popen:
    cwd = Path(sys.executable).anchor
    flags = ["app-server", "--stdio", "-c", "project_root_markers=[]", "-c", "analytics.enabled=false"]
    command, options = cli_command(codex, flags, home)
    if os.name == "nt":
        options["creationflags"] = subprocess.CREATE_NO_WINDOW
    else:
        options["start_new_session"] = True
    return subprocess.Popen(
        command, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, **options,
    )


def _stop(process: subprocess.Popen, *, graceful: bool) -> None:
    if graceful:
        try:
            process.wait(timeout=0.25)
            return
        except subprocess.TimeoutExpired:
            pass
    if os.name == "nt" and process.poll() is None:
        # A Windows npm shim and its Node process can both keep pipes open.
        with suppress(OSError, KeyError, subprocess.TimeoutExpired):
            taskkill = Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"
            subprocess.run(
                [str(taskkill), "/PID", str(process.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW, timeout=1,
            )
    if os.name != "nt":
        with suppress(OSError):
            os.killpg(process.pid, signal.SIGKILL)
    with suppress(OSError):
        process.kill()
    try:
        process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        raise RuntimeError("Не удалось завершить сервер Codex.") from None


def _send(process: subprocess.Popen, message: dict) -> None:
    process.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
    process.stdin.flush()


def _request(process: subprocess.Popen, method: str, request_id: int, params: dict) -> dict:
    _send(process, {"method": method, "id": request_id, "params": params})
    for line in process.stdout:
        if not line.strip():
            continue
        message = json.loads(line.decode("utf-8"))
        if not isinstance(message, dict):
            raise RuntimeError(_PROTOCOL_ERROR)
        if "method" in message or "id" not in message:
            continue
        if type(message["id"]) is not int or message["id"] != request_id:
            continue
        if "error" in message:
            raise RuntimeError("Сервер Codex отклонил запрос списка чатов.")
        result = message.get("result")
        if isinstance(result, dict):
            return result
        raise RuntimeError(_PROTOCOL_ERROR)
    raise RuntimeError("Сервер Codex закрыл соединение до ответа.")


def _collect(process: subprocess.Popen) -> list[dict]:
    _request(process, "initialize", 0, {
        "clientInfo": {"name": "codex_team", "title": "Codex Team", "version": "1.0"},
    })
    _send(process, {"method": "initialized", "params": {}})
    params = _LIST_PARAMS.copy()
    threads = {}
    seen_cursors = set()
    request_id = 1
    while True:
        page = _request(process, "thread/list", request_id, params)
        data = page.get("data")
        if not isinstance(data, list) or "nextCursor" not in page:
            raise RuntimeError(_PROTOCOL_ERROR)
        for item in data:
            if not isinstance(item, dict):
                raise RuntimeError(_PROTOCOL_ERROR)
            thread_id, cwd, updated_at = (item.get(key) for key in ("id", "cwd", "updatedAt"))
            if not isinstance(thread_id, str) or not isinstance(cwd, str) or type(updated_at) is not int:
                raise RuntimeError(_PROTOCOL_ERROR)
            thread_id = str(UUID(thread_id))
            threads[thread_id] = {"id": thread_id, "cwd": cwd, "updatedAt": updated_at}
        cursor = page["nextCursor"]
        if cursor is None:
            return list(threads.values())
        if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
            raise RuntimeError(_PROTOCOL_ERROR)
        seen_cursors.add(cursor)
        params["cursor"] = cursor
        request_id += 1


def fetch_threads(codex: str, home: Path, *, timeout: float = 45) -> list[dict]:
    """List non-archived top-level chats using an absolute CLI and CODEX_HOME."""
    if not Path(codex).is_absolute() or not home.is_absolute():
        raise RuntimeError("Для Codex CLI и CODEX_HOME требуются абсолютные пути.")
    if not math.isfinite(timeout) or timeout <= 0:
        raise RuntimeError("Тайм-аут запроса Codex должен быть положительным конечным числом.")
    deadline = time.monotonic() + timeout
    try:
        process = _start(Path(codex), home)
    except (OSError, KeyError, ValueError):
        raise RuntimeError("Не удалось запустить локальный сервер Codex.") from None

    # Pipe I/O can block on every supported OS. The caller owns the deadline
    # and disconnects the process even if the worker has not read a line.
    outcome = queue.Queue()

    def exchange() -> None:
        try:
            result = _collect(process)
        except RuntimeError as error:
            result = str(error)
        except (ValueError, RecursionError):
            result = _PROTOCOL_ERROR
        except OSError:
            result = "Не удалось обменяться данными с сервером Codex."
        finally:
            for stream in (process.stdin, process.stdout):
                with suppress(OSError):
                    stream.close()
        outcome.put(result)

    graceful = False
    try:
        threading.Thread(target=exchange, daemon=True).start()
        try:
            result = outcome.get(timeout=max(0, deadline - time.monotonic()))
        except queue.Empty:
            raise RuntimeError("Истекло время ожидания ответа сервера Codex.") from None
        graceful = True
        if isinstance(result, str):
            raise RuntimeError(result)
        return result
    finally:
        _stop(process, graceful=graceful)
