"""Установка без прав администратора. Настройки моделей основного чата остаются прежними."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import tomllib

import autostart
import registry

SRC = Path(__file__).resolve().parent
MODULES = ("team.py", "registry.py", "autostart.py", "setup_team.py")
ROLES = [f"{team}_{level}" for team in ("sol", "terra") for level in ("medium", "high", "xhigh", "ultra")]
MARKER = b"<!-- codex-team:public-v1 -->"


def catalog(cli, home):
    try:
        command, options = registry.cli_command(Path(cli), ["debug", "models"], home)
        result = subprocess.run(
            command, **options,
            cwd=Path(sys.executable).anchor, stdin=subprocess.DEVNULL, capture_output=True,
            timeout=30, check=True)
        return {m["slug"]: [item["effort"] for item in m["supported_reasoning_levels"]]
                for m in json.loads(result.stdout)["models"] if m.get("visibility") == "list"}
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        return {}


def profile(name, models):
    raw = (SRC/"agents"/(name+".toml")).read_text(encoding="utf-8")
    fields = tomllib.loads(raw)
    if fields["name"] != name:
        raise ValueError(f"Неверное имя роли {name}")
    levels = models.get(fields["model"], [])
    order = ["low", "medium", "high", "xhigh", "ultra"]
    candidates = [s for s in order[:order.index(fields["model_reasoning_effort"])+1] if s in levels]
    if candidates:
        fields["model_reasoning_effort"] = candidates[-1]
    else:
        del fields["model"], fields["model_reasoning_effort"]
    content = "".join(f"{key} = {json.dumps(value, ensure_ascii=False)}\n" for key, value in fields.items())
    return content.encode("utf-8")


def plan(home, models, cfg):
    if cfg.get("agents", {}).get("enabled") is False:
        raise RuntimeError("В настройках Codex выключены субагенты. Для одного списка есть --index-only.")
    rules = home/"AGENTS.override.md"
    if not rules.is_file() or not rules.read_bytes().strip():
        rules = home/"AGENTS.md"
    if rules.is_symlink() or (home/"agents").is_symlink():
        raise RuntimeError("Пути инструкций и профилей не должны быть символьными ссылками.")
    old = rules.read_bytes() if rules.exists() else None
    if MARKER in (old or b"") or b"<!-- codex-team:v2 -->" in (old or b""):
        raise RuntimeError("Уже есть правила Codex Team. Для добавления списка используйте --index-only.")
    segment = b"\n\n"+(SRC/"instructions.md").read_text(encoding="utf-8").encode("utf-8")
    if len((old or b"")+segment) > cfg.get("project_doc_max_bytes",32768):
        raise RuntimeError("Общие правила превысят лимит Codex. Освободите место в инструкциях.")
    for path in (home/"agents").glob("*.toml"):
        if path.is_file() and tomllib.loads(path.read_text(encoding="utf-8")).get("name") in ROLES:
            raise RuntimeError(f"Профиль занят, установку остановили до изменений — {path.name}")
    files = {}
    for name in ROLES:
        path = home/"agents"/(name+".toml")
        if path.exists() or path.is_symlink():
            raise RuntimeError(f"Файл профиля уже существует — {path.name}")
        files[path] = profile(name, models)
    return rules, old, segment, files


def startup(home, on):
    if not on:
        autostart.disable(home)
        return
    autostart.enable(home)
    if os.name == "nt":
        subprocess.Popen([str(Path(sys.executable).with_name("pythonw.exe")), "-I", "-B",
                          str(home/"codex-team/team.py"), "watch"],
                         cwd=home, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)


def install(team, home, args):
    root = team.data(home)
    if root.is_symlink():
        raise RuntimeError("Недопустимая ссылка на каталог установки.")
    if (root/"installation.json").is_file():
        print("Уже установлено. Для смены режима сначала выполните uninstall.")
        return
    if root.exists():
        raise RuntimeError("Каталог codex-team уже занят. Он оставлен без изменений.")
    if os.name != "nt":
        os.umask(0o077)
    cli = team.find_cli(args.codex)
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    state = {"version":1, "index_only":args.index_only, "codex":cli, "profiles":{}}
    if not args.index_only:
        models = {} if args.inherit_model else catalog(cli, home)
        rules, old, segment, files = plan(home, models, team.config(home))
        state.update(rules=rules.name, had_rules=old is not None, segment=segment.decode("utf-8"))
        state["profiles"] = {p.name:hashlib.sha256(b).hexdigest() for p,b in files.items()}
    # Не устанавливаем фоновую задачу, пока не проверен доступ к списку чатов.
    threads = team.registry.fetch_threads(cli, home)
    root.mkdir(mode=0o700)
    created = []
    try:
        for name in MODULES:
            team.atomic(root/name,(SRC/name).read_bytes())
        if not args.index_only:
            (home/"agents").mkdir(mode=0o700,exist_ok=True)
            for path,content in files.items():
                with path.open("xb") as f:
                    created.append(path)
                    f.write(content)
                role = tomllib.loads(content.decode("utf-8"))
                print(role["name"], role.get("model","наследование"), role.get("model_reasoning_effort",""))
            if old is not None:
                team.atomic(root/"instructions.before",old)
            if (rules.read_bytes() if rules.exists() else None) != old:
                raise RuntimeError("Инструкции изменились во время установки.")
            team.atomic(rules,(old or b"")+segment)
        team.save(root/"installation.json", state)
    except BaseException:
        if not args.index_only and rules.is_file() and rules.read_bytes()==(old or b"")+segment:
            if old is None:
                rules.unlink()
            else:
                team.atomic(rules,old)
        for path in created:
            path.unlink(missing_ok=True)
        for name in (*MODULES,"instructions.before","installation.json"):
            (root/name).unlink(missing_ok=True)
        root.rmdir()
        raise
    print("Установлено в",root)
    try:
        team.sync(home, threads)
    except (OSError, RuntimeError) as err:
        raise RuntimeError(f"Файлы установлены. Автозапуск не включён. Проверьте sync и autostart on. {err}") from err
    if not args.no_autostart:
        try:
            startup(home, True)
        except (OSError, RuntimeError) as err:
            raise RuntimeError(f"Базовая установка завершена. Проверьте автозапуск через status. {err}") from err


def uninstall(team, home):
    root = team.data(home)
    opts = team.settings(home)
    if root.is_symlink() or opts.get("version") != 1:
        raise RuntimeError("Неизвестный каталог установки.")
    if autostart.enabled(home) or (sys.platform == "linux" and any(
            autostart._read_unit(autostart._unit_directory()/name, home, strict=False) is not None
            for name in ("codex-team-sync.service", "codex-team-sync.timer"))):
        startup(home, False)
    if os.name == "nt":
        # Дождаться выхода pythonw после снятия регистрации.
        for _ in range(60):
            try:
                with team.lock(root/"watch.lock"):
                    break
            except RuntimeError:
                time.sleep(1)
        else:
            raise RuntimeError("Фоновая синхронизация ещё работает. Повторите uninstall позже.")
    with team.lock(root/"sync.lock"):
        if not opts["index_only"]:
            if opts["rules"] not in ("AGENTS.md","AGENTS.override.md"):
                raise RuntimeError("Неизвестный путь инструкций.")
            path = home/opts["rules"]
            segment = opts["segment"].encode("utf-8")
            if path.is_file() and not path.is_symlink() and segment.startswith(b"\n\n"+MARKER):
                current = path.read_bytes()
                if current.count(segment)==1:
                    restored = current.replace(segment,b"",1)
                    if restored or opts["had_rules"]:
                        team.atomic(path,restored)
                    else:
                        path.unlink()
                else:
                    print("Изменённый блок инструкций оставлен для ручной проверки.")
            for role in ROLES:
                path = home/"agents"/(role+".toml")
                if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
                    continue
                if hashlib.sha256(path.read_bytes()).hexdigest()==opts["profiles"].get(path.name):
                    path.unlink()
                else:
                    print("Изменённый профиль сохранён",path.name)
        for name in ("index.json","last-error.json"):
            (root/name).unlink(missing_ok=True)
    archive = home/f"codex-team-backup-{time.time_ns()}"
    root.rename(archive)
    print("Память проектов сохранена. Архив программы и исходных инструкций",archive)
