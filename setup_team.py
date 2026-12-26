"""Установка без прав администратора и выбор уровня координатора по запросу."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import tomllib

import autostart
import recovery
import registry

SRC = Path(__file__).resolve().parent
MODULES = ("team.py", "registry.py", "autostart.py", "setup_team.py", "recovery.py")
ROLES = [f"{team}_{level}" for team in ("sol", "terra") for level in ("medium", "high", "xhigh", "ultra")]
MARKER = b"<!-- codex-team:public-v1 -->"
ASTRA = "gpt-6.3-astra"
EFFORT = re.compile(rb"""(?m)^([ \t]*model_reasoning_effort[ \t]*=[ \t]*)(["'])[a-z]+\2([ \t]*(?:#[^\r\n]*)?\r?)$""")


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


def change_effort(raw, value, *, add_model=False):
    """Keep TOML formatting, comments and all unrelated bytes intact."""
    parsed = tomllib.loads(raw.decode("utf-8"))
    if not re.fullmatch(r"[a-z]+", value):
        return None
    newline = b"\r\n" if b"\r\n" in raw else b"\n"
    expected = dict(parsed, model=ASTRA, model_reasoning_effort=value)
    if "model_reasoning_effort" in parsed:
        updated, count = EFFORT.subn(
            lambda match: match[1] + match[2] + value.encode() + match[2] + match[3], raw, count=1)
        if not count:
            return None
    else:
        updated = b'model_reasoning_effort = "' + value.encode() + b'"' + newline + raw
    if add_model:
        updated = b'model = "gpt-6.3-astra"' + newline + updated
    if tomllib.loads(updated.decode("utf-8")) != expected:
        return None
    return updated


def coordinator_plan(home, models):
    path = home / "config.toml"
    if path.is_symlink() or "low" not in models.get(ASTRA, []):
        print("Уровень координатора сохранён. Требуется доступная Astra с поддержкой low.")
        return None
    raw = path.read_bytes() if path.exists() else None
    parsed = tomllib.loads((raw or b"").decode("utf-8"))
    original = parsed.get("model_reasoning_effort")
    add_model = "model" not in parsed
    if parsed.get("model", ASTRA) != ASTRA or original not in (None, "low", "medium", "high", "xhigh", "max", "ultra", "persistent", "minimal", "none"):
        print("Уровень координатора сохранён. Проверьте модель и настройку config.toml.")
        return None
    if original == "low" and not add_model:
        print("Координатор уже использует low.")
        return None
    updated = change_effort(raw or b"", "low", add_model=add_model)
    if updated is None:
        print("Уровень координатора сохранён. Требуется ручная проверка формата config.toml.")
        return None
    return raw, updated, {"original": original, "added_model": add_model, "had_config": raw is not None}


def restore_coordinator(team, home, state):
    saved = state.get("coordinator")
    if not saved:
        return
    path = home / "config.toml"
    if path.is_symlink() or not path.is_file():
        return
    current = path.read_bytes()
    parsed = tomllib.loads(current.decode("utf-8"))
    if parsed.get("model") != ASTRA or parsed.get("model_reasoning_effort") != "low":
        print("Изменённые пользователем настройки координатора сохранены.")
        return
    previous = saved["original"]
    expected = dict(parsed)
    if previous is None:
        restored, count = re.subn(rb'(?m)^model_reasoning_effort = "low"\r?\n', b"", current, count=1)
        del expected["model_reasoning_effort"]
        if not count:
            restored = None
    else:
        restored = change_effort(current, previous)
        expected["model_reasoning_effort"] = previous
    if restored is not None and saved["added_model"]:
        restored = re.sub(rb'(?m)^model = "gpt-6.3-astra"\r?\n', b"", restored, count=1)
        del expected["model"]
    if (restored is None or tomllib.loads(restored.decode("utf-8")) != expected
            or path.read_bytes() != current):
        print("Для восстановления уровня координатора нужна ручная сверка config.toml.")
        return
    if restored or saved["had_config"]:
        team.atomic(path, restored)
    else:
        path.unlink()


def check_recovery_conflict():
    if sys.platform != "linux":
        return
    base = Path.home()
    units = autostart._unit_directory()
    paths = (base/".local/share/codex-recovery/monitor.py",
             base/".local/state/codex-recovery/settings.json",
             units/"codex-recovery.timer", units/"codex-recovery.service")
    if any(path.exists() or path.is_symlink() for path in paths):
        raise RuntimeError("Обнаружена отдельная установка codex-recovery. Используйте один монитор.")


def enable_recovery(home, opts):
    if opts["index_only"] or opts.get("version") != 2:
        raise RuntimeError("Для восстановления требуется полная установка текущей версии.")
    check_recovery_conflict()
    if not autostart.enabled(home):
        raise RuntimeError("Сначала включите автозапуск через autostart on.")
    recovery.enable(home)


def disable_recovery(home, opts):
    if opts.get("version") != 2 or opts["index_only"]:
        return True
    return recovery.disable(home, opts["codex"])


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
        print("Уже установлено. Для обновления сначала выполните uninstall установленной копией.")
        return
    if root.exists():
        raise RuntimeError("Каталог codex-team уже занят. Он оставлен без изменений.")
    use_low = getattr(args, "coordinator_low", False)
    use_recovery = getattr(args, "recovery", False)
    if args.index_only and (use_low or use_recovery):
        raise RuntimeError("--index-only несовместим с --coordinator-low и --recovery.")
    if use_low and args.inherit_model:
        raise RuntimeError("--coordinator-low требует проверки каталога моделей без --inherit-model.")
    if use_recovery:
        if args.no_autostart:
            raise RuntimeError("--recovery требует автозапуска. Для ручной установки используйте recovery on позже.")
        check_recovery_conflict()
    if os.name != "nt":
        os.umask(0o077)
    cli = team.find_cli(args.codex)
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    state = {"version":2, "index_only":args.index_only, "codex":cli, "profiles":{}}
    coordinator = None
    if not args.index_only:
        models = {} if args.inherit_model else catalog(cli, home)
        rules, old, segment, files = plan(home, models, team.config(home))
        if use_low:
            coordinator = coordinator_plan(home, models)
            if coordinator:
                state["coordinator"] = coordinator[2]
        state.update(rules=rules.name, had_rules=old is not None, segment=segment.decode("utf-8"))
        state["profiles"] = {p.name:hashlib.sha256(b).hexdigest() for p,b in files.items()}
    # Не устанавливаем фоновую задачу, пока не проверен доступ к списку чатов.
    threads = team.registry.fetch_threads(cli, home)
    root.mkdir(mode=0o700)
    created = []
    changed_config = False
    try:
        for name in MODULES:
            team.atomic(root/name,(SRC/name).read_bytes())
        if not args.index_only:
            recovery.initialize(home)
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
            if coordinator:
                config = home/"config.toml"
                if config.is_symlink() or (config.read_bytes() if config.exists() else None) != coordinator[0]:
                    raise RuntimeError("config.toml изменился во время установки.")
                team.atomic(config, coordinator[1])
                changed_config = True
                print("Координатор gpt-6.3-astra использует low.")
        team.save(root/"installation.json", state)
    except BaseException:
        if changed_config and not config.is_symlink() and config.read_bytes() == coordinator[1]:
            if coordinator[0] is None:
                config.unlink()
            else:
                team.atomic(config, coordinator[0])
        if not args.index_only and rules.is_file() and rules.read_bytes()==(old or b"")+segment:
            if old is None:
                rules.unlink()
            else:
                team.atomic(rules,old)
        for path in created:
            path.unlink(missing_ok=True)
        for name in (*MODULES,"instructions.before","installation.json","recovery.json","recovery.lock"):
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
            if use_recovery:
                enable_recovery(home, state)
                print("Автоматическое продолжение включено для будущих остановок по квоте.")
        except (OSError, RuntimeError) as err:
            raise RuntimeError(f"Базовая установка завершена. Проверьте автозапуск через status. {err}") from err


def uninstall(team, home):
    root = team.data(home)
    opts = team.settings(home)
    if root.is_symlink() or opts.get("version") not in (1, 2):
        raise RuntimeError("Неизвестный каталог установки.")
    if not disable_recovery(home, opts):
        raise RuntimeError("Восстановление выключено. Отзыв сообщения не подтверждён. Проверьте очередь в Desktop.")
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
            restore_coordinator(team, home, opts)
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
        if opts.get("version") == 2 and not opts["index_only"]:
            for name in ("recovery.json", "recovery.lock"):
                (root/name).unlink(missing_ok=True)
    archive = home/f"codex-team-backup-{time.time_ns()}"
    root.rename(archive)
    print("Память проектов сохранена. Архив программы и исходных инструкций",archive)
