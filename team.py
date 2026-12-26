#!/usr/bin/env python3
"""Codex Team — локальный список проектов и диалогов. Python 3.11+."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time

if sys.version_info < (3, 11):
    sys.exit("Установите Python версии 3.11 или новее.")
import tomllib

SOURCE = Path(__file__).resolve().parent
sys.path.insert(0, str(SOURCE))
import autostart
import recovery
import registry
import setup_team

MEMORY = {
    "project": "Назначение и требования", "architecture": "Архитектура",
    "decisions": "Решения и причины", "research": "Источники и выводы",
    "conventions": "Разработка и проверки", "known_issues": "Известные проблемы",
    "current_state": "Состояние и следующий шаг", "roadmap": "План работ",
}


def codex_home() -> Path:
    if SOURCE.name == "codex-team" and (SOURCE / "installation.json").is_file():
        return SOURCE.parent
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()


def data(home):
    return home / "codex-team"


def settings(home):
    path = data(home) / "installation.json"
    if not path.is_file():
        raise RuntimeError("Установка не найдена. Запустите team.py install.")
    return json.loads(path.read_text(encoding="utf-8"))


def config(home):
    path = home / "config.toml"
    if not path.exists():
        return {}
    with path.open("rb") as f:
        return tomllib.load(f)


def atomic(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(content)
            f.flush()
            if path.exists() and os.name != "nt":
                os.fchmod(f.fileno(), stat.S_IMODE(path.stat().st_mode))
        except BaseException:
            f.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def save(path, obj):
    atomic(path, (json.dumps(obj, ensure_ascii=False, indent=2)+"\n").encode("utf-8"))


@contextmanager
def lock(path):
    with path.open("a+b") as f:
        try:
            if os.name == "nt":
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as err:
            raise RuntimeError("Другой экземпляр уже выполняет операцию.") from err
        yield


def find_cli(explicit=None):
    if explicit:
        choices = [explicit]
    else:
        choices = [shutil.which("codex"), "/usr/lib/chatgpt/resources/codex"]
    for entry in choices:
        if not entry:
            continue
        path = Path(entry).expanduser().absolute()
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    raise RuntimeError("Не найден Codex CLI. Укажите полный путь через install --codex ПУТЬ.")


def eligible(root):
    # Фоновая подготовка ограничена обычными папками текущего пользователя.
    try:
        home = Path.home().resolve()
        rel = root.relative_to(home)
        if not rel.parts or any(p.startswith(".") or not p.isprintable() for p in rel.parts):
            return False
        if not root.is_dir() or root.resolve(strict=True) != root:
            return False
        if os.name == "nt":
            return not any((home / path).lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                           for path in [rel, *rel.parents] if path.parts)
        return root.stat().st_uid == os.getuid() and not root.stat().st_mode & stat.S_IWOTH
    except (ValueError, RuntimeError, OSError):
        return False


def prepare(root):
    target = root / ".codex-local"
    if not eligible(root) or target.is_symlink() or target.exists():
        return False
    with tempfile.TemporaryDirectory(prefix=".codex-team-", dir=root) as tmp:
        base = Path(tmp)
        (base / ".gitignore").write_text("*\n", encoding="utf-8")
        (base / "AGENTS.md").write_text(
            "# Локальные правила\nИзучи назначение по запросу и файлам текущего проекта. "
            "Проверь местные инструкции, тесты и Git. Используй только память этой папки.\n",
            encoding="utf-8")
        (base / "memory").mkdir()
        for key, title in MEMORY.items():
            (base / "memory" / (key+".md")).write_text("# "+title+"\n\n", encoding="utf-8")
        if target.is_symlink() or target.exists():
            return False
        base.rename(target)
    return True


def project_paths(cfg):
    projects = cfg.get("projects", {})
    return {Path(name) for name, row in projects.items()
            if isinstance(row, dict) and row.get("trust_level") == "trusted" and Path(name).is_absolute()}


def sync(home, threads=None):
    root = data(home)
    opts = settings(home)
    with lock(root/"sync.lock"):
        trusted = project_paths(config(home))
        failures = created = 0
        if not opts["index_only"]:
            for path in trusted:
                try:
                    created += int(prepare(path))
                except OSError:
                    failures += 1
        # До успешного получения всех страниц предыдущий индекс остаётся доступен.
        if threads is None:
            threads = registry.fetch_threads(opts["codex"], home)
        paths = {str(p) for p in trusted} | {t["cwd"] for t in threads if t["cwd"]}
        snapshot = {"updated": int(time.time()), "projects": sorted(paths, key=str.casefold),
                    "threads": sorted(threads, key=lambda x: x["updatedAt"], reverse=True),
                    "errors": failures}
        save(root/"index.json", snapshot)
    print(f"Папок в списке — {len(paths)}, чатов — {len(threads)}, новых каталогов памяти — {created}.")
    if failures:
        raise RuntimeError(f"Не удалось создать каталоги памяти в {failures} папках.")
    return snapshot


def load_index(home):
    path = data(home)/"index.json"
    if not path.is_file():
        return sync(home)
    return json.loads(path.read_text(encoding="utf-8"))


def safe_label(text):
    return "".join(ch if ch.isprintable() else "?" for ch in text)


def display(snapshot, folder=None):
    for t in snapshot["threads"]:
        if folder is None or Path(t["cwd"]) == folder:
            date = datetime.fromtimestamp(t["updatedAt"]).strftime("%Y-%m-%d %H:%M")
            print(date, t["id"], safe_label(t["cwd"]))


def open_cli(home, folder, thread_id=None):
    if not folder.is_absolute() or not folder.is_dir():
        raise RuntimeError("Папка проекта недоступна.")
    exe = settings(home)["codex"]
    if not Path(exe).is_absolute() or not Path(exe).is_file():
        raise RuntimeError("Путь к Codex CLI изменился. Проверьте установку.")
    args = [] if thread_id is None else ["resume", thread_id]
    command, options = registry.cli_command(Path(exe), args, home)
    return subprocess.call(command, cwd=folder, **options)


def resume(home, snapshot, prefix):
    matches = [t for t in snapshot["threads"] if t["id"].startswith(prefix.lower())]
    if not prefix or len(matches) != 1:
        raise RuntimeError("Укажите уникальный ID чата или более длинное начало ID.")
    item = matches[0]
    from uuid import UUID
    return open_cli(home, Path(item["cwd"]), str(UUID(item["id"])))


def menu(home):
    snapshot = load_index(home)
    while True:
        lookup = {}
        for thread in snapshot["threads"]:
            lookup.setdefault(thread["cwd"], []).append(thread)
        print("\nCodex Team · проекты и чаты")
        for i, folder in enumerate(snapshot["projects"], 1):
            print(f'{i:3}. {safe_label(folder)} ({len(lookup.get(folder, []))})')
        choice = input("Папка по номеру, S — обновить, 0 — выйти › ").lower().strip()
        if choice == "0":
            return 0
        if choice == "s":
            snapshot = sync(home)
            continue
        if not choice.isdecimal() or len(choice)>8 or not 1 <= int(choice) <= len(snapshot["projects"]):
            continue
        folder = snapshot["projects"][int(choice)-1]
        chats = lookup.get(folder, [])
        for i, t in enumerate(chats, 1):
            print(i, datetime.fromtimestamp(t["updatedAt"]).strftime("%Y-%m-%d %H:%M"), t["id"])
        selected = input("Номер чата, N — новый чат, Enter — назад › ").lower().strip()
        if selected == "n":
            return open_cli(home, Path(folder))
        if selected.isdecimal() and len(selected)<=8 and 1 <= int(selected) <= len(chats):
            return resume(home, snapshot, chats[int(selected)-1]["id"])


def background(home):
    root = data(home)
    opts = settings(home)
    try:
        if opts.get("version") == 2 and not opts["index_only"] and recovery.status(home)["enabled"]:
            setup_team.check_recovery_conflict()
            recovery.tick(home, opts["codex"])
    finally:
        index = root / "index.json"
        if not index.is_file() or time.time() - index.stat().st_mtime >= 300:
            sync(home)


def watch(home):
    if os.name != "nt":
        raise RuntimeError("В Linux запуском управляет таймер systemd.")
    with lock(data(home)/"watch.lock"):
        while autostart.enabled(home):
            try:
                background(home)
            except (OSError, ValueError, RuntimeError):
                if (data(home)/"installation.json").is_file():
                    save(data(home)/"last-error.json", {"time": int(time.time())})
            for _ in range(3):
                time.sleep(5)
                if not autostart.enabled(home):
                    return


def recovery_command(home, opts, args):
    if opts.get("version") != 2 or opts["index_only"]:
        raise RuntimeError("Для восстановления требуется полная установка текущей версии.")
    if args.mode == "status":
        state = recovery.status(home)
        print("Автоматическое продолжение", "включено" if state["enabled"] else "выключено")
        print("Последняя проверка", state["last_status"])
        for thread_id, row in state["threads"].items():
            print(thread_id, row["status"], datetime.fromtimestamp(row["completed"]))
        if state["enabled"]:
            setup_team.check_recovery_conflict()
            if not autostart.enabled(home):
                raise RuntimeError("Автозапуск выключен. Проверьте autostart on.")
        return
    if args.mode == "on":
        setup_team.enable_recovery(home, opts)
        print("Автоматическое продолжение включено для будущих остановок по квоте.")
        return
    if args.mode == "off":
        confirmed = setup_team.disable_recovery(home, opts)
        print("Автоматическое продолжение выключено.")
    else:
        confirmed = recovery.cancel(home, opts["codex"], args.thread_id)
        if confirmed:
            print("Восстановление для указанного чата отменено.")
    if not confirmed:
        print("Отзыв сообщения не подтверждён. Проверьте чат и очередь в Desktop.")
        return 1


def main():
    parser = argparse.ArgumentParser(description="Codex Team · профили, память и список чатов")
    commands = parser.add_subparsers(dest="action")
    install = commands.add_parser("install", help="установить в профиль Codex")
    install.add_argument("--codex", help="абсолютный путь к codex или codex.cmd")
    install.add_argument("--no-autostart", action="store_true", help="установить без автозапуска")
    install.add_argument("--index-only", action="store_true", help="только учёт чатов и папок")
    install.add_argument("--inherit-model", action="store_true", help="наследовать модель и уровень родителя")
    install.add_argument("--coordinator-low", action="store_true", help="выбрать Astra low при поддержке каталога")
    install.add_argument("--recovery", action="store_true", help="включить продолжение после лимита в Codex Desktop")
    commands.add_parser("sync", help="обновить список сейчас")
    commands.add_parser("menu", help="выбрать папку или продолжить чат")
    commands.add_parser("watch", help="фоновый процесс Windows")
    commands.add_parser("background", help="один фоновый проход")
    recovery_parser = commands.add_parser("recovery", help="продолжение после лимита в Codex Desktop")
    recovery_modes = recovery_parser.add_subparsers(dest="mode", required=True)
    for mode in ("status", "on", "off"):
        recovery_modes.add_parser(mode)
    recovery_modes.add_parser("cancel").add_argument("thread_id")
    commands.add_parser("status", help="показать состояние")
    commands.add_parser("uninstall", help="отключить и убрать настройки, сохранив память")
    commands.add_parser("chats", help="показать чаты").add_argument("--project", type=Path)
    commands.add_parser("resume", help="продолжить чат по ID").add_argument("id")
    commands.add_parser("autostart", help="управление автозапуском").add_argument("mode", choices=["on","off"])
    args = parser.parse_args()
    home = codex_home()
    action = args.action
    if action == "install":
        return setup_team.install(sys.modules[__name__], home, args)
    opts = settings(home)
    if action == "uninstall":
        return setup_team.uninstall(sys.modules[__name__], home)
    if action == "recovery":
        return recovery_command(home, opts, args)
    if action == "autostart":
        if args.mode == "off" and not setup_team.disable_recovery(home, opts):
            setup_team.startup(home, False)
            print("Автозапуск выключен. Отзыв сообщения не подтверждён. Проверьте очередь в Desktop.")
            return 1
        if args.mode == "on" and opts.get("version") == 1:
            raise RuntimeError("Для версии 1 используйте установленный team.py или переустановите программу.")
        return setup_team.startup(home, args.mode == "on")
    if action == "sync":
        sync(home)
    elif action == "watch":
        watch(home)
    elif action == "background":
        background(home)
    elif action == "status":
        print("Профиль Codex", home)
        print("Режим", "только список" if opts["index_only"] else "профили и список")
        print("Автозапуск", "включён" if autostart.enabled(home) else "выключен")
        if opts.get("version") == 2 and not opts["index_only"]:
            recovery_command(home, opts, argparse.Namespace(mode="status"))
            cfg = config(home)
            print("Координатор", cfg.get("model", "по умолчанию"), cfg.get("model_reasoning_effort", "по умолчанию"))
        snapshot = load_index(home)
        print("Последнее обновление", datetime.fromtimestamp(snapshot["updated"]))
        print("Рабочих папок", len(snapshot["projects"]), "Чатов", len(snapshot["threads"]))
        if snapshot["errors"]:
            print("Ошибок подготовки памяти", snapshot["errors"])
        last = data(home)/"last-error.json"
        if last.is_file() and last.stat().st_mtime > (data(home)/"index.json").stat().st_mtime:
            print("Последняя фоновая проверка Windows не удалась. Проверьте recovery status и sync.")
    elif action == "chats":
        display(load_index(home), args.project.resolve() if args.project else None)
    elif action == "resume":
        return resume(home, load_index(home), args.id)
    else:
        return menu(home)


if __name__ == "__main__":
    if os.name == "nt":
        for stream in (sys.stdout, sys.stderr):
            if stream is not None and not stream.isatty():
                stream.reconfigure(encoding="utf-8")
    try:
        sys.exit(main())
    except (EOFError, KeyboardInterrupt):
        sys.exit(0)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(f"Codex Team — {error}")
