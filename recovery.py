"""Portable, opt-in quota recovery for local Codex Desktop sessions."""

import contextlib
import json
import os
import queue
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from pathlib import Path
from uuid import UUID, uuid4

import registry


SCAN_INTERVAL = 60
PENDING_INTERVAL = 15
STABILIZE_SECONDS = 15
RETRY_COOLDOWN = 300
MAX_RETRIES_PER_HOUR = 3
RECEIPT_GRACE_SECONDS = 120
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
SOURCE_KINDS = ["cli", "vscode", "appServer"]
TERMINAL = {"cancelled", "superseded", "attempted", "queued", "uncertain", "queue-retracted"}
DELIVERIES = {"attempted", "queued", "uncertain"}
PROMPT = (
    "Автовосстановление {marker}. Прерванный ход {turn}, завершённый по UTC {completed}. "
    "Автоматическое продолжение после подтверждённого восстановления лимита подписки. "
    "Astra, сначала проверь контекст и хронологию именно этого сорвавшегося хода. Если после "
    "него и до этого автоматического сообщения был новый пользовательский ход, отмена, "
    "замена задания, ручное продолжение или другая работа, ничего не запускай и сообщи "
    "о пропуске устаревшего восстановления. При любой неопределённости также остановись. "
    "Если ход по-прежнему актуален, продолжи его в этом же чате. Проверь через исполнителей "
    "фактически достигнутый прогресс, продолжи существующие остановленные дочерние потоки, "
    "если клиент поддерживает их возобновление. Если это невозможно, поручай другому "
    "исполнителю только проверку и завершение оставшейся части. Соблюдай прежний объём, "
    "политики одобрения и ограничения, включая запрет обхода лимитов и покупок. "
    "Не повторяй завершённые действия и не работай самостоятельно за исполнителей."
)


class ProtocolError(RuntimeError):
    """No remote response bodies or credential details may leave this module."""


def as_uuid(value):
    if not isinstance(value, str):
        raise ProtocolError("invalid identifier")
    try:
        return str(UUID(value))
    except ValueError:
        raise ProtocolError("invalid identifier") from None


def timestamp(value):
    return type(value) is int and value > 0

class Rpc:
    """Use the already supported CLI launcher; pipe reads have deadlines on both OSes."""

    def __init__(self, codex, codex_home):
        self.process = registry._start(Path(codex), Path(codex_home))
        self.request_id = 0
        self.broken = False

    def __enter__(self):
        try:
            self.request("initialize", {
                "clientInfo": {"name": "codex_team_recovery", "title": "Codex Team Recovery", "version": "1.0"},
                "capabilities": {"experimentalApi": True},
            })
            self.send({"method": "initialized", "params": {}})
            return self
        except BaseException:
            self.close()
            raise

    def __exit__(self, *_):
        self.close()

    def close(self):
        if not self.broken:
            with contextlib.suppress(OSError):
                self.process.stdin.close()
        try:
            registry._stop(self.process, graceful=not self.broken)
        finally:
            for stream in (self.process.stdin, self.process.stdout):
                with contextlib.suppress(OSError, ValueError):
                    stream.close()

    def _bounded(self, operation):
        outcome = queue.Queue(maxsize=1)

        def exchange():
            try:
                outcome.put((True, operation()))
            except (OSError, ValueError, RuntimeError, RecursionError, TypeError):
                outcome.put((False, None))

        threading.Thread(target=exchange, daemon=True).start()
        try:
            success, result = outcome.get(timeout=30)
        except queue.Empty:
            self.broken = True
            raise ProtocolError("request timeout") from None
        if not success:
            self.broken = True
            raise ProtocolError("request refused or disconnected")
        return result

    def _send(self, value):
        self.process.stdin.write((json.dumps(value) + "\n").encode("utf-8"))
        self.process.stdin.flush()

    def send(self, value):
        self._bounded(lambda: self._send(value))

    def request(self, method, params):
        self.request_id += 1
        current = self.request_id

        def exchange():
            self._send({"id": current, "method": method, "params": params})
            while True:
                line = self.process.stdout.readline(MAX_RESPONSE_BYTES + 1)
                if not line or len(line) > MAX_RESPONSE_BYTES or not line.endswith(b"\n"):
                    raise ProtocolError("invalid or oversized metadata response")
                if not line.strip():
                    continue
                value = json.loads(line)
                if not isinstance(value, dict):
                    raise ProtocolError("invalid response")
                # Never approve an interactive request in a background process.
                if "method" in value:
                    if "id" in value:
                        self._send({"id": value["id"], "error": {"code": -32601, "message": "Interactive client required"}})
                    continue
                if type(value.get("id")) is not int or value["id"] != current:
                    continue
                if "error" in value or not isinstance(value.get("result"), dict):
                    raise ProtocolError("request refused")
                return value["result"]

        return self._bounded(exchange)


def trusted_projects(codex_home):
    personal_home = Path.home().resolve()
    config = codex_home / "config.toml"
    if not config.is_file():
        return []
    with config.open("rb") as stream:
        projects = tomllib.load(stream).get("projects", {})
    result = []
    for value, entry in projects.items():
        if not isinstance(entry, dict) or entry.get("trust_level") != "trusted":
            continue
        root = Path(value)
        try:
            relative = root.relative_to(personal_home)
            if not relative.parts or any(part.startswith(".") or not part.isprintable() for part in relative.parts):
                continue
            if root.resolve(strict=True) != root or not root.is_dir():
                continue
            if os.name == "nt":
                if any((personal_home / part).lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                       for part in [relative, *relative.parents] if part.parts):
                    continue
            else:
                metadata = root.stat()
                if metadata.st_uid != os.getuid() or metadata.st_mode & stat.S_IWOTH:
                    continue
        except (ValueError, OSError, RuntimeError):
            continue
        result.append(str(root))
    return sorted(set(result))


def rows(rpc, method, params):
    cursor = None
    seen = set()
    for _ in range(1000):
        request = dict(params)
        if cursor is not None:
            request["cursor"] = cursor
        response = rpc.request(method, request)
        data = response.get("data")
        if not isinstance(data, list) or "nextCursor" not in response:
            raise ProtocolError("invalid pagination")
        yield from data
        cursor = response["nextCursor"]
        if cursor is None:
            return
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            raise ProtocolError("invalid pagination")
        seen.add(cursor)
    raise ProtocolError("pagination limit")


def thread_eligible(thread, projects):
    return (
        isinstance(thread, dict) and thread.get("cwd") in projects
        and thread.get("source") in SOURCE_KINDS and thread.get("originator") == "Codex Desktop"
        and thread.get("ephemeral") is False
        and thread.get("modelProvider") == "openai"
        and isinstance(thread.get("model"), str) and bool(thread["model"])
        and thread.get("archived") is not True
        and not thread.get("parentThreadId") and not thread.get("attachedToThreadId")
    )


def latest(rpc, thread_id):
    response = rpc.request("thread/turns/list", {
        "threadId": thread_id, "limit": 1, "sortDirection": "desc", "itemsView": "notLoaded",
    })
    data = response.get("data")
    if not isinstance(data, list) or len(data) > 1:
        raise ProtocolError("invalid latest turn")
    if not data:
        return None
    turn = data[0]
    if turn.get("itemsView") != "notLoaded" or turn.get("items") != []:
        raise ProtocolError("metadata-only turn unavailable")
    error = turn.get("error") or {}
    return {
        "turn": as_uuid(turn.get("id")), "status": turn.get("status"),
        "quota": turn.get("status") == "failed" and error.get("codexErrorInfo") == "usageLimitExceeded",
        "completed": turn.get("completedAt"),
    }


def rate_snapshot(rpc, now):
    response = rpc.request("account/rateLimits/read", {})
    now = now() if callable(now) else now
    ordinary = response.get("ordinaryUsageAllowed")
    buckets = response.get("rateLimitsByLimitId")
    if type(ordinary) is not bool or not isinstance(buckets, dict) or not buckets or "codex" not in buckets:
        raise ProtocolError("rate limit confirmation unavailable")
    if not ordinary:
        return False
    for bucket in buckets.values():
        if not isinstance(bucket, dict):
            raise ProtocolError("invalid limit bucket")
        if bucket.get("spendControlReached") is not False or bucket.get("individualLimit") is not None:
            return False
        if bucket.get("rateLimitReachedType") is not None:
            return False
        count = 0
        for name in ("primary", "secondary"):
            window = bucket.get(name)
            if window is None:
                continue
            duration, reset, percent = (window.get(key) for key in ("windowDurationMins", "resetsAt", "usedPercent"))
            if not timestamp(duration) or not timestamp(reset) or type(percent) is not int or percent < 0:
                raise ProtocolError("invalid limit window")
            if percent >= 100 or reset <= now:
                return False
            count += 1
        if not count:
            raise ProtocolError("missing limit window")
    return True


def recovery_prompt(row):
    return PROMPT.format(marker=row["marker"], turn=row["turn"],
                         completed=time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(row["completed"])))


def discover(rpc, state, projects, now):
    active = state["threads"]
    found = set()
    for thread in rows(rpc, "thread/list", {
        "currentAccountOnly": False, "archived": False, "sourceKinds": SOURCE_KINDS,
        "cwd": projects, "modelProviders": ["openai"], "limit": 100,
        "sortKey": "updated_at", "sortDirection": "desc", "useStateDbOnly": True,
    }):
        if not thread_eligible(thread, projects):
            continue
        thread_id = as_uuid(thread.get("id"))
        if thread_id in found:
            continue
        found.add(thread_id)
        previous = active.get(thread_id)
        updated = thread.get("updatedAt")
        if not previous and (not timestamp(updated) or updated < state["enabled_at"]):
            continue
        # Query latest again even when updatedAt has the same second as the previous scan.
        turn = latest(rpc, thread_id)
        if previous and turn and turn["turn"] == previous["turn"]:
            if not turn["quota"] and previous["status"] not in TERMINAL:
                previous["status"] = "superseded"
            continue
        if not turn or not turn["quota"] or not timestamp(turn["completed"]) or not state["enabled_at"] < turn["completed"] <= now():
            if previous and previous["status"] not in TERMINAL:
                previous["status"] = "superseded"
            continue
        if turn["turn"] in state["retired"]:
            if previous and previous["status"] not in TERMINAL:
                previous["status"] = "superseded"
            continue
        # A previous delivery whose outcome is unknown must be reconciled before replacing its record.
        if previous and previous["status"] in DELIVERIES and not previous.get("cleanup_checked"):
            continue
        if previous and previous["turn"] not in state["retired"]:
            state["retired"].append(previous["turn"])
        active[thread_id] = {"turn": turn["turn"], "completed": turn["completed"], "status": "waiting-quota"}
    for thread_id, row in active.items():
        if thread_id not in found and row["status"] not in TERMINAL:
            row["status"] = "superseded"


def queued_items(rpc, thread_id):
    return list(rows(rpc, "thread/queue/list", {"threadId": thread_id, "limit": 100}))


def own_queue_id(rpc, thread_id, row):
    items = queued_items(rpc, thread_id)
    if not row.get("marker"):
        return None
    # The CLI does not let us supply clientUserMessageId. Match only our exact unique
    # generated input if the process died before its receipt. No user text is persisted.
    expected = recovery_prompt(row)
    matches = []
    for item in items:
        if row.get("queued_id") and item.get("id") != row["queued_id"]:
            continue
        content = item.get("input")
        if (isinstance(content, list) and len(content) == 1 and isinstance(content[0], dict)
                and content[0].get("type") == "text"
                and content[0].get("text") == expected):
            matches.append(as_uuid(item.get("id")))
        elif row.get("queued_id"):
            # A user may have edited the queued submission after our receipt.
            raise ProtocolError("queued content changed")
    if len(matches) > 1:
        raise ProtocolError("ambiguous own queue marker")
    return matches[0] if matches else None


def listed_current(rpc, thread_id, projects):
    found = list(rows(rpc, "thread/list", {
        "currentAccountOnly": False, "archived": False, "sourceKinds": SOURCE_KINDS,
        "includedThreadIds": [thread_id], "cwd": projects, "limit": 1,
    }))
    return len(found) == 1 and thread_eligible(found[0], projects) and found[0].get("id") == thread_id


def desktop_eligible(rpc, thread_id, row, projects):
    if not listed_current(rpc, thread_id, projects):
        return False
    thread = rpc.request("thread/read", {"threadId": thread_id, "includeTurns": False}).get("thread")
    if not thread_eligible(thread, projects) or thread.get("id") != thread_id:
        return False
    if thread.get("status", {}).get("type") not in {"notLoaded", "idle", "systemError"}:
        return False
    turn = latest(rpc, thread_id)
    return bool(turn and turn["turn"] == row["turn"] and turn["quota"] and turn["completed"] == row["completed"])


def _desktop_names():
    configured = os.environ.get("CODEX_TEAM_DESKTOP")
    if configured is not None:
        image = Path(configured)
        return {image.name.casefold()} if image.is_absolute() else set()
    return {"chatgpt.exe", "codex.exe"} if os.name == "nt" else {"chatgpt", "codex"}


def _desktop_image(executable, codex):
    """Require a running Desktop image, not just a similarly named CLI."""
    if executable.name.casefold() not in _desktop_names():
        return False
    try:
        if not executable.is_file() or executable.samefile(codex):
            return False
        configured = os.environ.get("CODEX_TEAM_DESKTOP")
        if configured and executable.resolve(strict=True) != Path(configured).resolve(strict=True):
            return False
        resources = executable.parent / "resources"
        return (resources / "app.asar").is_file() or (resources / "webview.asar").is_file()
    except (OSError, RuntimeError):
        return False


def _linux_desktop_running(codex):
    try:
        processes = Path("/proc").iterdir()
        for process in processes:
            if not process.name.isdecimal():
                continue
            try:
                if process.stat().st_uid == os.getuid() and _desktop_image((process / "exe").readlink(), codex):
                    return True
            except OSError:
                continue
    except OSError:
        pass
    return False


def _windows_desktop_running(codex):
    """Enumerate process names and executable paths in the current Windows user session."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    handle = wintypes.HANDLE
    dword = wintypes.DWORD
    pointer = ctypes.c_void_p

    class ProcessEntry(ctypes.Structure):
        _fields_ = [("dwSize", dword), ("cntUsage", dword), ("th32ProcessID", dword),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", dword),
                    ("cntThreads", dword), ("th32ParentProcessID", dword),
                    ("pcPriClassBase", wintypes.LONG), ("dwFlags", dword),
                    ("szExeFile", wintypes.WCHAR * 260)]

    def bind(library, name, args, result):
        function = getattr(library, name)
        function.argtypes = args
        function.restype = result
        return function

    snapshot = bind(kernel, "CreateToolhelp32Snapshot", [dword, dword], handle)
    first = bind(kernel, "Process32FirstW", [handle, ctypes.POINTER(ProcessEntry)], wintypes.BOOL)
    following = bind(kernel, "Process32NextW", [handle, ctypes.POINTER(ProcessEntry)], wintypes.BOOL)
    close = bind(kernel, "CloseHandle", [handle], wintypes.BOOL)
    open_process = bind(kernel, "OpenProcess", [dword, wintypes.BOOL, dword], handle)
    session_id = bind(kernel, "ProcessIdToSessionId", [dword, ctypes.POINTER(dword)], wintypes.BOOL)
    image_name = bind(kernel, "QueryFullProcessImageNameW", [handle, dword, wintypes.LPWSTR, ctypes.POINTER(dword)], wintypes.BOOL)
    current_process = bind(kernel, "GetCurrentProcess", [], handle)
    open_token = bind(advapi, "OpenProcessToken", [handle, dword, ctypes.POINTER(handle)], wintypes.BOOL)
    token_info = bind(advapi, "GetTokenInformation", [handle, ctypes.c_int, pointer, dword, ctypes.POINTER(dword)], wintypes.BOOL)
    equal_sid = bind(advapi, "EqualSid", [pointer, pointer], wintypes.BOOL)

    def sid_buffer(process):
        token = handle()
        if not open_token(process, 0x0008, ctypes.byref(token)):
            return None
        try:
            size = dword()
            token_info(token, 1, None, 0, ctypes.byref(size))
            if not size.value or size.value > 65536:
                return None
            buffer = ctypes.create_string_buffer(size.value)
            return buffer if token_info(token, 1, buffer, size, ctypes.byref(size)) else None
        finally:
            close(token)

    def sid_pointer(buffer):
        return ctypes.cast(buffer, ctypes.POINTER(pointer)).contents.value

    our_session = dword()
    if not session_id(os.getpid(), ctypes.byref(our_session)):
        return False
    our_sid = sid_buffer(current_process())
    if our_sid is None:
        return False
    listing = snapshot(0x00000002, 0)
    if listing is None or listing == pointer(-1).value:
        return False
    try:
        entry = ProcessEntry()
        entry.dwSize = ctypes.sizeof(entry)
        available = first(listing, ctypes.byref(entry))
        names = _desktop_names()
        while available:
            if entry.szExeFile.casefold() in names:
                pid = entry.th32ProcessID
                candidate_session = dword()
                if session_id(pid, ctypes.byref(candidate_session)) and candidate_session.value == our_session.value:
                    process = open_process(0x1000, False, pid)
                    if process:
                        try:
                            candidate_sid = sid_buffer(process)
                            if candidate_sid is not None and equal_sid(sid_pointer(our_sid), sid_pointer(candidate_sid)):
                                image = ctypes.create_unicode_buffer(32768)
                                size = dword(len(image))
                                if image_name(process, 0, image, ctypes.byref(size)) and _desktop_image(Path(image.value), codex):
                                    return True
                        finally:
                            close(process)
            available = following(listing, ctypes.byref(entry))
    finally:
        close(listing)
    return False


def desktop_running(codex):
    try:
        if os.name == "nt":
            return _windows_desktop_running(codex)
        if sys.platform == "linux":
            return _linux_desktop_running(codex)
    except (OSError, ValueError, AttributeError):
        pass
    return False


def queue_command(codex, home, thread_id, prompt):
    """Only our generated prompt crosses the Windows cmd.exe shim boundary."""
    thread_id = as_uuid(thread_id)
    if os.name != "nt" or codex.suffix.lower() != ".cmd":
        return registry.cli_command(codex, ["queue", "--thread", thread_id, "--message", prompt], home)
    if any(character in prompt for character in '\r\n"%!&|<>^'):
        raise ProtocolError("unsafe generated queue input")
    placeholder = "CODEXTEAMRECOVERYMESSAGE"
    command, options = registry.cli_command(codex, ["queue", "--thread", thread_id, "--message", placeholder], home)
    if not isinstance(command, str) or not command.endswith(placeholder + '"'):
        raise ProtocolError("unsupported Windows CLI launcher")
    command = command[:-len(placeholder)-1] + '"%CODEX_TEAM_RECOVERY_TEXT%""'
    options["env"]["CODEX_TEAM_RECOVERY_TEXT"] = prompt
    return command, options


def run_cli(command, options, *, timeout):
    options = dict(options)
    if os.name == "nt":
        options["creationflags"] = subprocess.CREATE_NO_WINDOW
    else:
        options["start_new_session"] = True
    process = subprocess.Popen(command, **options, cwd=Path(sys.executable).anchor,
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        registry._stop(process, graceful=False)
        raise
    finally:
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                stream.close()
    return subprocess.CompletedProcess(command, process.returncode,
                                       stdout.decode("utf-8", errors="replace"),
                                       stderr.decode("utf-8", errors="replace"))


def chatgpt_login(codex, codex_home, command=run_cli):
    """Check only the authentication method, without reading account files or identity."""
    argv, options = registry.cli_command(codex, ["login", "status"], codex_home)
    result = command(argv, options, timeout=10)
    return result.returncode == 0 and "Logged in using ChatGPT" in (result.stdout.strip(), result.stderr.strip())


def delete_queued(rpc, thread_id, queued_id):
    result = rpc.request("thread/queue/delete", {"threadId": thread_id, "queuedSubmissionId": queued_id})
    if result.get("deleted") is not True:
        raise ProtocolError("queue retraction not confirmed")


def desktop_dispatch(reader, codex, codex_home, thread_id, row, projects, state, save, now,
                     command=None, sleep=time.sleep):
    """Use the CLI's durable queue, which a running Desktop client consumes itself."""
    if row["status"] in TERMINAL or row["turn"] in state["retired"]:
        return False
    if not desktop_eligible(reader, thread_id, row, projects) or queued_items(reader, thread_id):
        return False
    if not chatgpt_login(codex, codex_home) or not rate_snapshot(reader, now):
        return False
    if not chatgpt_login(codex, codex_home) or not desktop_running(codex):
        return False
    # Trust can be withdrawn while the quota request is in flight.
    projects = trusted_projects(codex_home)
    if not projects or queued_items(reader, thread_id) or not desktop_eligible(reader, thread_id, row, projects):
        return False
    row.update(status="attempted", marker=str(uuid4()), attempted_at=now())
    state["attempts"].setdefault(thread_id, []).append(row["attempted_at"])
    reconcile(state)
    save()  # A failed or ambiguous call must never be attempted a second time.
    try:
        argv, options = queue_command(codex, codex_home, thread_id, recovery_prompt(row))
        result = (command or run_cli)(argv, options, timeout=30)
        receipt = re.fullmatch(r"Queued message ([0-9a-fA-F-]+) for thread ([0-9a-fA-F-]+)\.\s*", result.stdout)
        if result.returncode or not receipt or as_uuid(receipt[2]) != thread_id:
            raise ProtocolError("queue receipt unavailable")
        row.update(queued_id=as_uuid(receipt[1]), status="queued", queued_at=now())
        save()
        for attempt in range(5):
            queued_id = own_queue_id(reader, thread_id, row)
            if queued_id is None:
                row["cleanup_checked"] = True
                save()
                return True  # Consumed or dismissed; only initial receipt is verified.
            if not desktop_eligible(reader, thread_id, row, projects) or attempt == 4:
                delete_queued(reader, thread_id, queued_id)
                row["status"] = "queue-retracted"
                save()
                return False
            sleep(2)
        return False
    except (ProtocolError, OSError, ValueError, TypeError, AttributeError, KeyError, subprocess.SubprocessError):
        row["status"] = "uncertain"
        save()
        retract_stale(reader, state, projects, save, now(), only=thread_id, force=True)
        return False


def retract_stale(reader, state, projects, save, now, *, force=False, only=None):
    verified = True
    for thread_id, row in state["threads"].items():
        if only is not None and thread_id != only:
            continue
        status = row.get("status")
        if status not in DELIVERIES:
            continue
        if not row.get("marker"):
            verified = False
            continue
        if row.get("cleanup_checked") and not force:
            if status != "queued":
                verified = False
            continue
        try:
            if not listed_current(reader, thread_id, projects):
                verified = False
                if status in {"attempted", "uncertain"}:
                    row["status"] = "uncertain"
                    save()
                continue
            queued_id = own_queue_id(reader, thread_id, row)
            if queued_id is None:
                settled = now - row["attempted_at"] >= RECEIPT_GRACE_SECONDS
                if status == "queued" or settled:
                    row["cleanup_checked"] = True
                if status in {"attempted", "uncertain"}:
                    # A fresh queue check after shutdown establishes absence, never delivery.
                    # Earlier cached cleanup_checked values cannot authorize removal.
                    if not (force and not state["enabled"] and settled):
                        verified = False
                    row["status"] = "uncertain"
                save()
                continue
            row["queued_id"] = queued_id
            save()
            if (force or now - row["attempted_at"] >= 10
                    or not desktop_eligible(reader, thread_id, row, projects)):
                delete_queued(reader, thread_id, queued_id)
                row["status"] = "queue-retracted"
                save()
        except (ProtocolError, OSError, ValueError, TypeError, AttributeError, KeyError):
            verified = False
            row["status"] = "uncertain"
            save()
    return verified


def _state_path(home):
    root = Path(home) / "codex-team"
    if not root.is_absolute() or not root.is_dir() or root.is_symlink():
        raise ProtocolError("invalid installation directory")
    if os.name == "nt" and root.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ProtocolError("invalid installation directory")
    return root / "recovery.json"


def atomic_json(path, value):
    if path.is_symlink():
        raise ProtocolError("unsafe state path")
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            if os.name != "nt":
                os.fchmod(stream.fileno(), 0o600)
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
        if os.name != "nt":
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


@contextlib.contextmanager
def state_lock(home, *, wait=0):
    lock_path = _state_path(home).with_name("recovery.lock")
    if lock_path.is_symlink():
        raise ProtocolError("unsafe recovery lock")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags, 0o600)
    with os.fdopen(fd, "r+b") as stream:
        if os.name == "nt":
            import msvcrt
            if stream.seek(0, os.SEEK_END) == 0:
                stream.write(b"\0")
                stream.flush()
            stream.seek(0)
            acquire = lambda: msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            acquire = lambda: fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        deadline = time.monotonic() + wait
        while True:
            try:
                acquire()
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise ProtocolError("recovery already running") from None
                time.sleep(0.1)
        yield


def load_json(path):
    if path.is_symlink():
        raise ProtocolError("unsafe state path")
    with path.open(encoding="utf-8") as stream:
        state = json.load(stream)
    if not isinstance(state, dict) or state.get("version") != 1:
        raise ProtocolError("unknown recovery state format")
    if (type(state.get("enabled")) is not bool or type(state.get("enabled_at")) is not int
            or not isinstance(state.get("threads"), dict) or not isinstance(state.get("attempts"), dict)
            or not isinstance(state.get("retired"), list)):
        raise ProtocolError("invalid recovery state")
    return state


def reconcile(state):
    for row in state["threads"].values():
        if row["status"] in TERMINAL and row["turn"] not in state["retired"]:
            state["retired"].append(row["turn"])


def summary(state):
    counts = {}
    for row in state["threads"].values():
        status = row["status"]
        counts[status] = counts.get(status, 0) + 1
    return " ".join(f"{key}={value}" for key, value in sorted(counts.items())) or "none"


def run_cycle(home, codex, state, save, now=lambda: int(time.time())):
    if not state["enabled"]:
        return "disabled"
    codex_home = Path(home)
    codex = Path(codex)
    if not codex.is_absolute():
        raise ProtocolError("absolute Codex path required")
    projects = trusted_projects(codex_home)
    if not projects:
        return "no trusted projects"
    with Rpc(codex, codex_home) as reader:
        retract_stale(reader, state, projects, save, now())
        reconcile(state)
        discover(reader, state, projects, now)
        reconcile(state)
        save()
        pending = []
        for thread_id, row in state["threads"].items():
            if row["status"] in TERMINAL:
                continue
            current = now()
            attempts = [at for at in state["attempts"].get(thread_id, []) if current - at < 3600]
            state["attempts"][thread_id] = attempts
            if current - row["completed"] < STABILIZE_SECONDS:
                row["status"] = "stabilizing"
            elif len(attempts) >= MAX_RETRIES_PER_HOUR or (attempts and current - attempts[-1] < RETRY_COOLDOWN):
                row["status"] = "retry-cooldown"
            else:
                pending.append((thread_id, row))
        if not pending or not desktop_running(codex):
            for _, row in pending:
                row["status"] = "waiting-desktop"
            save()
            return summary(state)
        if not chatgpt_login(codex, codex_home) or not rate_snapshot(reader, now):
            for _, row in pending:
                row["status"] = "waiting-quota"
            save()
            return summary(state)
        for thread_id, row in pending:
            row["status"] = "ready"
            desktop_dispatch(reader, codex, codex_home, thread_id, row, projects, state, save, now)
            if row.get("marker"):
                break
        reconcile(state)
        save()
        return summary(state)


def initial_state(enabled=False):
    return {"version": 1, "enabled": bool(enabled), "enabled_at": int(time.time()) if enabled else 0,
            "threads": {}, "retired": [], "attempts": {}, "next_scan": 0, "last_status": "installed"}


def initialize(home, enabled=False):
    """Idempotent installation or migration: never reset existing eligibility history."""
    path = _state_path(home)
    with state_lock(home):
        if path.exists():
            load_json(path)
        else:
            atomic_json(path, initial_state(enabled))


def enable(home):
    path = _state_path(home)
    with state_lock(home, wait=30):
        state = load_json(path)
        if not state["enabled"]:
            state["enabled"] = True
            state["enabled_at"] = int(time.time())
            state["next_scan"] = 0
            atomic_json(path, state)


def cleanup(home, codex, state, save, *, only=None):
    unresolved = [row for thread_id, row in state["threads"].items()
                  if (only is None or thread_id == only) and row["status"] in DELIVERIES
                  and (row["status"] != "queued" or not row.get("cleanup_checked"))]
    if not unresolved:
        return True
    try:
        projects = trusted_projects(Path(home))
        if not projects or not Path(codex).is_absolute():
            return False
        with Rpc(Path(codex), Path(home)) as reader:
            return retract_stale(reader, state, projects, save, int(time.time()), force=True, only=only)
    except (RuntimeError, OSError, ValueError, TypeError, AttributeError, KeyError, subprocess.SubprocessError):
        return False


def disable(home, codex):
    path = _state_path(home)
    with state_lock(home, wait=30):
        state = load_json(path)
        state["enabled"] = False
        for row in state["threads"].values():
            if row["status"] not in TERMINAL:
                row["status"] = "cancelled"
        reconcile(state)
        save = lambda: atomic_json(path, state)
        save()
        return cleanup(home, codex, state, save)


def status(home):
    path = _state_path(home)
    if not path.exists():
        return {"enabled": False, "last_status": "not initialized", "threads": {}}
    state = load_json(path)
    return {"enabled": state["enabled"], "last_status": state["last_status"],
            "threads": {key: {"status": row["status"], "completed": row["completed"]}
                        for key, row in state["threads"].items()}}


def cancel(home, codex, thread_id):
    path = _state_path(home)
    thread_id = as_uuid(thread_id)
    with state_lock(home, wait=30):
        state = load_json(path)
        row = state["threads"].get(thread_id)
        if row is None:
            raise ProtocolError("no recorded failure for thread")
        save = lambda: atomic_json(path, state)
        if row["status"] in DELIVERIES:
            cleanup(home, codex, state, save, only=thread_id)
            return row["status"] == "queue-retracted"
        row["status"] = "cancelled"
        reconcile(state)
        save()
        return True


def tick(home, codex):
    """Run at most one scheduled scan. A busy monitor never causes another delivery."""
    path = _state_path(home)
    if not path.exists():
        return "not initialized"
    try:
        with state_lock(home):
            state = load_json(path)
            if not state["enabled"]:
                return "disabled"
            if int(time.time()) < state.get("next_scan", 0):
                return state["last_status"]
            save = lambda: atomic_json(path, state)
            try:
                output = run_cycle(home, codex, state, save)
            except (RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
                output = "recovery metadata or client unavailable"
            pending = any(row["status"] not in TERMINAL for row in state["threads"].values())
            state["next_scan"] = int(time.time()) + (PENDING_INTERVAL if pending else SCAN_INTERVAL)
            state["last_status"] = output
            save()
            return output
    except ProtocolError as error:
        if str(error) == "recovery already running":
            return "busy"
        raise
