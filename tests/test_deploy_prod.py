"""Проверяет переключение и возврат без Docker, GitHub и production VPS."""

from __future__ import annotations

from contextlib import closing, nullcontext
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts import deploy_prepare as prep
from scripts import deploy_prod as prod
from scripts.select_deploy_release import SelectedRelease


OLD_SHA = "a" * 40
NEW_SHA = "b" * 40
OLD_IMAGE = "sha256:" + "1" * 64
NEW_IMAGE = "sha256:" + "2" * 64


class FakeHost(prod.Host):
    """Хранит наблюдаемые изменения канала и unit только в памяти."""

    def __init__(self, root: Path) -> None:
        """Создаёт искусственный checkout и SQLite с одной миграцией."""
        super().__init__(root / "checkout", root / "state")
        self.checkout.mkdir()
        self.state_dir.mkdir()
        migrations = self.checkout / "compadre_assistant/core/data/sqlite/migrations"
        migrations.mkdir(parents=True)
        (migrations / "0001_initial_schema.sql").write_text("-- test", encoding="utf-8")
        data = self.checkout / "data"
        data.mkdir()
        with closing(sqlite3.connect(data / "app.db")) as connection:
            connection.execute("CREATE TABLE schema_migrations (version INTEGER, name TEXT)")
            connection.execute("INSERT INTO schema_migrations VALUES (1, '0001_initial_schema.sql')")
            connection.commit()
        self.head = OLD_SHA
        self.current_image = OLD_IMAGE
        self.running = True
        self.policy = "unless-stopped"
        self.pin = prep.pinned_tag(OLD_SHA)
        self.timer_state = {"enabled": True, "active": True}
        self.actions: list[str] = []
        self.fail_candidate = False
        self.replace_on_activate = False
        prep.write_state(self.state_dir, self.checkout, {
            "stage": "success", "last_good": {"version": "v1.0.0", "sha": OLD_SHA,
                "image_id": OLD_IMAGE, "tag": prep.pinned_tag(OLD_SHA)}})

    def predeploy(self, selected, candidate_id, before, expected, good, old_sha, old_id):
        """Отделяет fake state machine от сетевой и SQLite проверки evidence."""
        self.require_baseline(good, old_sha, old_id)
        self.actions.append("predeploy")

    def run(self, *args: str, env: dict[str, str] | None = None) -> str:
        """Возвращает только нужный фиктивный Git HEAD."""
        if args == ("git", "rev-parse", "HEAD"):
            return self.head
        raise AssertionError(args)

    def installed(self, old_id: str, old_sha: str) -> None:
        """Подтверждает согласованность старого pin в fake host."""
        assert old_id == OLD_IMAGE and old_sha == OLD_SHA

    def controller_sha(self) -> str:
        """Возвращает отдельный SHA синтетического controller snapshot."""
        return "c" * 40

    def require_compose_pin(self, tag: str, *, critical: bool = False) -> None:
        """Фиксирует проверку временного restart=no override."""
        self.actions.append("compose_critical" if critical else "compose_normal")

    def require_no_duplicate_polling(self) -> None:
        """Подтверждает отсутствие другого fake Docker polling."""
        self.actions.append("no_duplicate")

    def select(self, version: str) -> SelectedRelease:
        """Возвращает один проверенный fake Release и CI run."""
        return SelectedRelease("karateka-git/compadre-assistant", version, "release/1.0",
                               NEW_SHA, 5, "main-full.yml", 8, 1)

    def select_emergency(self, version: str) -> SelectedRelease:
        """Возвращает аварийный Release с неуспешным полным CI."""
        return SelectedRelease("karateka-git/compadre-assistant", version, "release/1.0",
                               NEW_SHA, 5, "main-full.yml", 8, 1, "emergency",
                               "сбой production", "failure", "https://github.com/example/run/8",
                               "pending", "https://github.com/example/run/8")

    def initiator(self) -> str:
        """Фиксирует тестового sudo инициатора без обращения к системе."""
        return "user (uid=1000)"

    def fetch(self, selected: SelectedRelease) -> None:
        """Переключает только фиктивный checkout."""
        self.head = selected.sha
        self.actions.append("fetch")

    def restore_checkout(self, sha: str) -> None:
        """Возвращает fake checkout к старому commit."""
        self.head = sha
        self.actions.append("checkout_old")

    def image(self, reference: str) -> dict:
        """Возвращает два неизменяемых fake image ID."""
        image_id = NEW_IMAGE if reference in (NEW_IMAGE, prep.pinned_tag(NEW_SHA)) else OLD_IMAGE
        sha = NEW_SHA if image_id == NEW_IMAGE else OLD_SHA
        return {"Id": image_id, "Config": {"Labels": {prep.OCI_REVISION: sha}}}

    def containers(self) -> dict:
        """Представляет два канала на одном текущем образе."""
        return {name: {"Id": name, "Image": self.current_image,
                       "Config": {"Labels": {prep.OCI_REVISION: OLD_SHA if self.current_image == OLD_IMAGE else NEW_SHA}},
                       "State": {"Running": self.running, "Health": {"Status": "healthy"}},
                       "RestartCount": 0,
                       "HostConfig": {"RestartPolicy": {"Name": self.policy}}}
                for name in prep.CHANNELS}

    def runtime_tag(self) -> str:
        """Читает фиктивный pin."""
        return self.pin

    def set_runtime(self, tag: str, expected_id: str) -> None:
        """Фиксирует смену pin только на известный ID."""
        assert self.image(tag)["Id"] == expected_id
        self.pin = tag
        self.actions.append("pin")

    def marker(self, enabled: bool) -> None:
        """Сохраняет marker во внешнем временном каталоге."""
        path = self.state_dir / "deploy-in-progress"
        if enabled:
            path.write_text("critical", encoding="utf-8")
        else:
            path.unlink(missing_ok=True)
        self.actions.append("marker_on" if enabled else "marker_off")

    def timer_snapshot(self) -> dict[str, bool]:
        """Возвращает копию текущих параметров таймера."""
        return self.timer_state.copy()

    def timer_suspend(self) -> None:
        """Отключает таймер в fake host."""
        self.timer_state = {"enabled": False, "active": False}
        self.actions.append("timer_off")

    def timer_restore(self, snapshot: dict[str, bool]) -> None:
        """Восстанавливает запомненное состояние таймера."""
        self.timer_state = snapshot.copy()
        self.actions.append("timer_on")

    def restart_policy(self, value: str) -> None:
        """Фиксирует запрет автозапуска до остановки."""
        self.policy = value
        self.actions.append("restart_" + value)

    def stop_both(self) -> None:
        """Останавливает оба fake канала."""
        self.running = False
        self.actions.append("stop_both")

    def start_both(self, tag: str, expected_id: str) -> None:
        """Запускает оба fake канала с проверенным pin."""
        self.require_compose_pin(tag, critical=True)
        self.current_image = expected_id
        self.running = True
        self.policy = "no"
        self.actions.append("start_both")

    def activate_unit(self) -> None:
        """Имитирует штатный запуск service после завершения critical override."""
        self.actions.append("unit_active")
        if self.replace_on_activate and self.current_image == NEW_IMAGE:
            self.current_image = OLD_IMAGE

    def verify_both(self, expected_id: str, expected_sha: str | None, *, timeout: int = 120) -> None:
        """Имитирует отказ одного candidate канала или общий успех."""
        self.actions.append("verify_both")
        if self.current_image != expected_id or not self.running:
            raise prod.DeployError("Неверный образ")
        if self.fail_candidate and expected_id == NEW_IMAGE:
            raise prod.DeployError("VK не подтвердил Long Poll")

    def verify_installed(self, good: dict) -> None:
        """Проверяет fake pin и оба канала без нового запуска."""
        assert good["image_id"] == self.current_image and self.running

    def migrate(self, image_id: str) -> None:
        """Применяет новые fake SQL после остановки writers."""
        assert image_id == NEW_IMAGE
        self.actions.append("migrate")
        migrations = self.checkout / "compadre_assistant/core/data/sqlite/migrations"
        with closing(sqlite3.connect(self.checkout / "data/app.db")) as connection:
            applied = connection.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
            for version, path in enumerate(sorted(migrations.glob("*.sql")), start=1):
                if version > applied:
                    connection.executescript(path.read_text(encoding="utf-8"))
                    connection.execute("INSERT INTO schema_migrations VALUES (?, ?)",
                                       (version, path.name))
            connection.commit()


class ReleaseAuthenticationTests(unittest.TestCase):
    """Проверяет выбор API для Release без вывода private token."""

    def _host(self, root: Path) -> prod.Host:
        """Создаёт внешний state отдельно от тестового checkout."""
        checkout = root / "checkout"
        state = root / "state"
        checkout.mkdir()
        state.mkdir()
        return prod.Host(checkout, state)

    def test_private_token_used_for_normal_emergency_and_repeated_select(self) -> None:
        """Оба selector и повтор recovery получают authenticated API."""
        with TemporaryDirectory() as temporary:
            host = self._host(Path(temporary))
            (host.state_dir / "github-read-token").write_text("placeholder", encoding="utf-8")
            with patch.object(prod.compatibility, "private_text", return_value="private-token") as read, patch.object(
                    prod, "GitHub", side_effect=lambda repository, token, **kwargs:
                    SimpleNamespace(repository=repository, token=token, kwargs=kwargs)) as github, patch.object(
                    prod, "select_release", side_effect=lambda api, version: (api.token, version)) as normal, patch.object(
                    prod, "select_emergency_release", side_effect=lambda api, version: (api.token, version)) as emergency:
                self.assertEqual(host.select("v3.2.0"), ("private-token", "v3.2.0"))
                self.assertEqual(host.select("v3.2.0"), ("private-token", "v3.2.0"))
                self.assertEqual(host.select_emergency("v3.2.1"), ("private-token", "v3.2.1"))
            self.assertEqual(read.call_count, 3)
            self.assertEqual(github.call_count, 3)
            self.assertTrue(all(call.args[1] == "private-token" and not call.kwargs
                                for call in github.call_args_list))
            self.assertEqual(normal.call_count, 2)
            emergency.assert_called_once()

    def test_legacy_without_token_uses_public_api_but_v2_fails_closed(self) -> None:
        """Анонимный selector остаётся только для состояния до SQLite v2."""
        with TemporaryDirectory() as temporary:
            host = self._host(Path(temporary))
            with patch.object(prod, "GitHub", return_value=object()) as github, patch.object(
                    prod, "select_release", return_value="legacy"):
                self.assertEqual(host.select("v3.1.0"), "legacy")
                github.assert_called_once_with(prod.EXPECTED_REPOSITORY, "", allow_anonymous=True)
            (host.state_dir / "active-db.json").write_text("{}", encoding="utf-8")
            with patch.object(prod, "GitHub") as github:
                with self.assertRaises(prod.DeployError):
                    host.select("v3.2.0")
                github.assert_not_called()
            (host.state_dir / "active-db.json").unlink()
            prep.write_state(host.state_dir, host.checkout, {"protocol_version": 2, "stage": "degraded"})
            with patch.object(prod, "GitHub") as github:
                with self.assertRaises(prod.DeployError):
                    host.select("v3.2.0")
                github.assert_not_called()

    def test_malformed_existing_token_never_falls_back_to_anonymous(self) -> None:
        """Повреждённый private token закрывает обычный и аварийный путь."""
        with TemporaryDirectory() as temporary:
            host = self._host(Path(temporary))
            (host.state_dir / "github-read-token").write_text("placeholder", encoding="utf-8")
            with patch.object(prod.compatibility, "private_text", side_effect=prod.compatibility.PredeployError(
                    "SAFE_CONFIG_PERMISSIONS")), patch.object(prod, "GitHub") as github:
                with self.assertRaises(prod.compatibility.PredeployError):
                    host.select("v3.2.0")
                with self.assertRaises(prod.compatibility.PredeployError):
                    host.select_emergency("v3.2.1")
                github.assert_not_called()

    def test_anonymous_403_does_not_affect_two_authenticated_selects(self) -> None:
        """Синтетический public 403 не ломает два чтения с private token."""
        with TemporaryDirectory() as temporary:
            host = self._host(Path(temporary))

            def api(repository: str, token: str, *, allow_anonymous: bool = False):
                """Имитирует исчерпанный публичный лимит без передачи token наружу."""
                if not token:
                    raise prod.DeployError("public API 403")
                return SimpleNamespace(token=token)

            with patch.object(prod, "GitHub", side_effect=api), patch.object(
                    prod, "select_release", side_effect=lambda client, version: version):
                with self.assertRaisesRegex(prod.DeployError, "403"):
                    host.select("v3.1.0")
                (host.state_dir / "github-read-token").write_text("placeholder", encoding="utf-8")
                with patch.object(prod.compatibility, "private_text", return_value="private-token"):
                    self.assertEqual(host.select("v3.2.0"), "v3.2.0")
                    self.assertEqual(host.select("v3.2.0"), "v3.2.0")


class SystemdBootTests(unittest.TestCase):
    """Проверяет effective unit с фактическим порядком production drop-in."""

    def test_selector_python_uses_snapshot_before_checkout(self) -> None:
        """При cwd=checkout `-P` выбирает root snapshot для обоих helper."""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            checkout = root / "checkout"
            snapshot = root / "snapshot"
            for directory, label in ((checkout, "candidate"), (snapshot, "controller")):
                package = directory / "scripts"
                package.mkdir(parents=True)
                (package / "__init__.py").write_text("", encoding="utf-8")
                for module in ("deploy_runtime", "deploy_backup"):
                    (package / f"{module}.py").write_text(
                        f"print({label!r})\n", encoding="utf-8")
            environment = os.environ.copy()
            environment["PYTHONPATH"] = str(snapshot)
            for module in ("deploy_runtime", "deploy_backup"):
                with self.subTest(module=module):
                    command = [sys.executable, "-P", "-B", "-m", f"scripts.{module}"]
                    result = subprocess.run(command, cwd=checkout, env=environment,
                                            text=True, capture_output=True, check=False)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.strip(), "controller")
                    unsafe = subprocess.run(command[:1] + command[2:], cwd=checkout,
                                            env=environment, text=True, capture_output=True,
                                            check=False)
                    self.assertEqual(unsafe.stdout.strip(), "candidate")

    def test_selector_templates_and_dbus_require_safe_path(self) -> None:
        """Main и backup templates используют `-P`; D-Bus без него закрыт."""
        self.assertEqual(prod.SELECTOR_EXEC[5:9], ["/opt/compadre-controller-python/bin/python3.12", "-P", "-B", "-m"])
        for template, module in (("obs-chat-bot-selector.conf", "deploy_runtime"),
                                 ("obs-chat-bot-backup-selector.conf", "deploy_backup")):
            source = prod.SOURCE_ROOT / "deploy" / template
            text = source.read_text(encoding="utf-8")
            self.assertIn(f"/opt/compadre-controller-python/bin/python3.12 -P -B -m scripts.{module}", text)
            self.assertNotIn(f"/opt/compadre-controller-python/bin/python3.12 -B -m scripts.{module}", text)
        with TemporaryDirectory() as temporary:
            host, unit = self._host(Path(temporary), legacy=False)
            unit["pinned"].write_bytes(
                (prod.SOURCE_ROOT / "deploy/obs-chat-bot-selector.conf").read_bytes())
            for name, command in (("ExecStartEx", prod.SELECTOR_EXEC),
                                  ("ExecStopEx", prod.SELECTOR_STOP)):
                unsafe = [part for part in command if part != "-P"]
                unit["replies"][name] = {"type": "a(sasasttttuii)",
                                         "data": [[unsafe[0], unsafe,
                                                   prod.PINNED_EXEC_FLAGS, 0, 0, 0, 0, 0, 0, 0]]}
            unit["replies"].update({
                "Type": {"type": "s", "data": "oneshot"},
                "KillMode": {"type": "s", "data": "control-group"},
                "Restart": {"type": "s", "data": "no"},
                "RemainAfterExit": {"type": "b", "data": True},
            })
            with patch.object(prod, "LEGACY_PINNED_DROPIN", unit["legacy"]), patch.object(
                    prod, "CHANNELS_DROPIN", unit["channels"]), patch.object(
                    prod, "PINNED_DROPIN", unit["pinned"]), patch.object(
                    host, "uses_selector_runtime", return_value=True):
                with self.assertRaises(prod.DeployError):
                    host.require_systemd_boot(unit["runtime"])

    @unittest.skipUnless(os.name == "posix" and shutil.which("systemd-analyze") and
                         Path("/usr/bin/docker").exists(),
                         "Нужен Linux с systemd-analyze и Docker CLI")
    def test_real_systemd_verifies_legacy_channels_and_late_pin(self) -> None:
        """Реальный parser systemd принимает три drop-in в production порядке."""
        import grp
        import pwd

        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            unit = root / "obs-chat-bot.service"
            unit.write_text(
                "[Unit]\nDescription=Test pinned Compose\n"
                "[Service]\nType=oneshot\nRemainAfterExit=yes\n"
                f"User={pwd.getpwuid(os.getuid()).pw_name}\n"
                f"Group={grp.getgrgid(os.getgid()).gr_name}\n"
                f"WorkingDirectory={root}\n"
                "ExecStart=/usr/bin/docker compose up -d vk_assistant tg_assistant\n"
                "ExecStop=/usr/bin/docker compose stop vk_assistant tg_assistant\n",
                encoding="utf-8",
            )
            dropins = root / "obs-chat-bot.service.d"
            dropins.mkdir()
            source = prod.SOURCE_ROOT / "deploy"
            shutil.copyfile(source / "obs-chat-bot-pinned-v101.conf",
                            dropins / "90-deploy-pinned.conf")
            (dropins / "channels.conf").write_text(
                "[Service]\nExecStart=\n"
                "ExecStart=/usr/bin/docker compose up -d vk_assistant tg_assistant\n"
                "ExecStop=\n"
                "ExecStop=/usr/bin/docker compose stop vk_assistant tg_assistant\n",
                encoding="utf-8",
            )
            shutil.copyfile(source / "obs-chat-bot-pinned.conf",
                            dropins / "zz-deploy-pinned.conf")
            env = os.environ.copy()
            env["SYSTEMD_UNIT_PATH"] = str(root)
            result = subprocess.run(
                ("systemd-analyze", "--man=no", "--recursive-errors=no", "verify", str(unit)),
                env=env, text=True, capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            text = (source / "obs-chat-bot-pinned.conf").read_text(encoding="utf-8")
            self.assertIn("ExecStart=!/usr/bin/docker compose up", text)
            self.assertIn("ExecStop=!/usr/bin/docker compose stop", text)

    def _host(self, root: Path, *, legacy: bool = True) -> tuple[prod.Host, dict]:
        """Создаёт ответы systemd D-Bus без доступа к серверному manager."""
        host = prod.Host(root / "checkout", root / "state")
        host.checkout.mkdir()
        host.state_dir.mkdir()
        runtime = host.state_dir / "runtime.env"
        old = root / "90-deploy-pinned.conf"
        channels = root / "channels.conf"
        pinned = root / "zz-deploy-pinned.conf"
        if legacy:
            old.write_text("old", encoding="utf-8")
        paths = [str(channels), str(pinned)]
        if legacy:
            paths.insert(0, str(old))
        replies = {
            "DropInPaths": " ".join(paths),
            "ExecStartEx": {"type": "a(sasasttttuii)",
                            "data": [["/usr/bin/docker", prod.PINNED_EXEC,
                                      ["no-setuid"], 0, 0, 0, 0, 0, 0, 0]]},
            "ExecStopEx": {"type": "a(sasasttttuii)",
                           "data": [["/usr/bin/docker", prod.PINNED_STOP,
                                     ["no-setuid"], 0, 0, 0, 0, 0, 0, 0]]},
            "User": {"type": "s", "data": "user"},
            "Group": {"type": "s", "data": "user"},
            "WorkingDirectory": {"type": "s", "data": str(host.checkout)},
            "EnvironmentFiles": {"type": "a(sb)",
                                 "data": [[str(runtime), False]]},
            "Conditions": {"type": "a(sbbsi)",
                           "data": [["ConditionPathExists", False, True,
                                     str(host.state_dir / "deploy-in-progress"), 0]]},
        }

        def run(*args: str, env: dict[str, str] | None = None) -> str:
            """Возвращает только проверяемые свойства synthetic unit."""
            if args[:2] == ("systemctl", "show"):
                return replies["DropInPaths"]
            if args[:3] == ("busctl", "--json=short", "get-property"):
                return json.dumps(replies[args[-1]])
            raise AssertionError(args)

        host.run = run  # type: ignore[method-assign]
        return host, {"legacy": old, "channels": channels, "pinned": pinned,
                      "runtime": runtime, "replies": replies}

    def test_late_dropin_wins_after_existing_channels(self) -> None:
        """Порядок 90, channels, zz закрепляет root-доступ для start и stop."""
        with TemporaryDirectory() as temporary:
            host, unit = self._host(Path(temporary))
            unit["replies"]["EnvironmentFiles"]["data"] *= 2
            unit["replies"]["Conditions"]["data"] *= 2
            with patch.object(prod, "LEGACY_PINNED_DROPIN", unit["legacy"]), patch.object(
                prod, "CHANNELS_DROPIN", unit["channels"],
            ), patch.object(prod, "PINNED_DROPIN", unit["pinned"]):
                host.require_systemd_boot(unit["runtime"])

    def test_clean_install_needs_only_channels_and_late_dropin(self) -> None:
        """Новый сервер не требует исторического файла 90."""
        with TemporaryDirectory() as temporary:
            host, unit = self._host(Path(temporary), legacy=False)
            with patch.object(prod, "LEGACY_PINNED_DROPIN", unit["legacy"]), patch.object(
                prod, "CHANNELS_DROPIN", unit["channels"],
            ), patch.object(prod, "PINNED_DROPIN", unit["pinned"]):
                host.require_systemd_boot(unit["runtime"])

    def test_original_order_is_rejected_before_stop(self) -> None:
        """Реальный порядок 90, channels отвергается до переключения каналов."""
        with TemporaryDirectory() as temporary:
            host, unit = self._host(Path(temporary))
            unit["replies"]["DropInPaths"] = f'{unit["legacy"]} {unit["channels"]}'
            unit["replies"]["ExecStartEx"]["data"][0][1] = [
                "/usr/bin/docker", "compose", "up", "-d", "vk_assistant", "tg_assistant",
            ]
            with patch.object(prod, "LEGACY_PINNED_DROPIN", unit["legacy"]), patch.object(
                prod, "CHANNELS_DROPIN", unit["channels"],
            ), patch.object(prod, "PINNED_DROPIN", unit["pinned"]):
                with self.assertRaises(prod.DeployError):
                    host.require_systemd_boot(unit["runtime"])

    def test_conflicting_later_dropin_is_rejected(self) -> None:
        """Даже исправный ExecStart не оправдывает неизвестный поздний override."""
        with TemporaryDirectory() as temporary:
            host, unit = self._host(Path(temporary))
            unit["replies"]["DropInPaths"] += f' {Path(temporary) / "zzz-conflict.conf"}'
            with patch.object(prod, "LEGACY_PINNED_DROPIN", unit["legacy"]), patch.object(
                prod, "CHANNELS_DROPIN", unit["channels"],
            ), patch.object(prod, "PINNED_DROPIN", unit["pinned"]):
                with self.assertRaises(prod.DeployError):
                    host.require_systemd_boot(unit["runtime"])

    def test_invalid_dbus_json_is_rejected(self) -> None:
        """Неожиданный ответ D-Bus не допускает критическую секцию."""
        with TemporaryDirectory() as temporary:
            host, unit = self._host(Path(temporary), legacy=False)
            original_run = host.run

            def invalid_reply(*args: str, env: dict[str, str] | None = None) -> str:
                """Имитирует повреждённый ответ busctl для свойства ExecStartEx."""
                if args[:3] == ("busctl", "--json=short", "get-property") and args[-1] == "ExecStartEx":
                    return "invalid-json"
                return original_run(*args, env=env)

            host.run = invalid_reply  # type: ignore[method-assign]
            with patch.object(prod, "LEGACY_PINNED_DROPIN", unit["legacy"]), patch.object(
                prod, "CHANNELS_DROPIN", unit["channels"],
            ), patch.object(prod, "PINNED_DROPIN", unit["pinned"]):
                with self.assertRaises(prod.DeployError):
                    host.require_systemd_boot(unit["runtime"])

    def test_selector_requires_scalar_true_remain_after_exit(self) -> None:
        """Selector принимает реальную D-Bus форму `b`, закрывая ложные ответы."""
        replies = (
            ({"type": "b", "data": True}, True),
            ({"type": "b", "data": False}, False),
            ({"type": "b", "data": [True]}, False),
            ({"type": "s", "data": True}, False),
            ({"type": "b", "data": 1}, False),
            ({"type": "b", "data": "true"}, False),
            ({"type": "b"}, False),
        )
        for remain, accepted in replies:
            with self.subTest(remain=remain), TemporaryDirectory() as temporary:
                host, unit = self._host(Path(temporary), legacy=False)
                unit["pinned"].write_bytes(
                    (prod.SOURCE_ROOT / "deploy/obs-chat-bot-selector.conf").read_bytes())
                for name, command in (("ExecStartEx", prod.SELECTOR_EXEC),
                                      ("ExecStopEx", prod.SELECTOR_STOP)):
                    unit["replies"][name] = {"type": "a(sasasttttuii)",
                                             "data": [[command[0], command,
                                                       prod.PINNED_EXEC_FLAGS, 0, 0, 0, 0, 0, 0, 0]]}
                unit["replies"].update({
                    "Type": {"type": "s", "data": "oneshot"},
                    "KillMode": {"type": "s", "data": "control-group"},
                    "Restart": {"type": "s", "data": "no"},
                    "RemainAfterExit": remain,
                })
                with patch.object(prod, "LEGACY_PINNED_DROPIN", unit["legacy"]), patch.object(
                        prod, "CHANNELS_DROPIN", unit["channels"],
                ), patch.object(prod, "PINNED_DROPIN", unit["pinned"]):
                    if accepted:
                        host.require_systemd_boot(unit["runtime"])
                    else:
                        with self.assertRaises(prod.DeployError):
                            host.require_systemd_boot(unit["runtime"])

    def test_effective_command_environment_and_condition_are_required(self) -> None:
        """Каждое обязательное свойство systemd проверяется независимо."""
        for property_name, changed in (
            ("ExecStartEx", [["/usr/bin/docker", ["/usr/bin/docker", "compose", "up", "-d"],
                              ["no-setuid"], 0, 0, 0, 0, 0, 0, 0]]),
            ("ExecStartEx", [["/usr/bin/docker", prod.PINNED_EXEC,
                              [], 0, 0, 0, 0, 0, 0, 0]]),
            ("ExecStartEx", [["/usr/bin/docker", prod.PINNED_EXEC,
                              ["privileged"], 0, 0, 0, 0, 0, 0, 0]]),
            ("ExecStopEx", [["/usr/bin/docker", prod.PINNED_STOP,
                             [], 0, 0, 0, 0, 0, 0, 0]]),
            ("ExecStopEx", [["/usr/bin/docker", ["/usr/bin/docker", "compose", "down"],
                             ["no-setuid"], 0, 0, 0, 0, 0, 0, 0]]),
            ("User", "root"),
            ("Group", "root"),
            ("WorkingDirectory", "/tmp/other-project"),
            ("EnvironmentFiles", [["/tmp/unpinned.env", False]]),
            ("Conditions", [["ConditionPathExists", False, False,
                             "/var/lib/compadre-assistant-deploy/deploy-in-progress", 0]]),
        ):
            with self.subTest(property=property_name), TemporaryDirectory() as temporary:
                host, unit = self._host(Path(temporary), legacy=False)
                unit["replies"][property_name]["data"] = changed
                with patch.object(prod, "LEGACY_PINNED_DROPIN", unit["legacy"]), patch.object(
                    prod, "CHANNELS_DROPIN", unit["channels"],
                ), patch.object(prod, "PINNED_DROPIN", unit["pinned"]):
                    with self.assertRaises(prod.DeployError):
                        host.require_systemd_boot(unit["runtime"])

    def test_private_pin_rejects_readable_or_replaced_files(self) -> None:
        """Preflight закрывает group/world доступ и symlink к root pin."""
        with TemporaryDirectory() as temporary:
            host = prod.Host(Path(temporary) / "checkout", Path(temporary) / "state")
            expected = {
                host.state_dir: stat.S_IFDIR | 0o700,
                host.state_dir / "runtime.env": stat.S_IFREG | 0o600,
                host.state_dir / "pinned-compose.yml": stat.S_IFREG | 0o600,
                host.state_dir / "critical-compose.yml": stat.S_IFREG | 0o600,
            }

            def fake_stat(path: Path) -> SimpleNamespace:
                """Возвращает только mode и owner для проверяемого пути."""
                return SimpleNamespace(st_mode=expected[path], st_uid=0, st_gid=0)

            with patch.object(Path, "lstat", autospec=True, side_effect=fake_stat):
                host.require_private_pin()
                for changed in (stat.S_IFREG | 0o644, stat.S_IFLNK | 0o600):
                    expected[host.state_dir / "pinned-compose.yml"] = changed
                    with self.assertRaises(prod.DeployError):
                        host.require_private_pin()
                expected[host.state_dir / "pinned-compose.yml"] = stat.S_IFREG | 0o600

            def nonroot_stat(path: Path) -> SimpleNamespace:
                """Имитирует приватный файл, принадлежащий непривилегированному UID."""
                return SimpleNamespace(st_mode=expected[path], st_uid=1000, st_gid=1000)

            with patch.object(Path, "lstat", autospec=True, side_effect=nonroot_stat):
                with self.assertRaises(prod.DeployError):
                    host.require_private_pin()

    def test_installed_accepts_only_checked_legacy_and_late_files(self) -> None:
        """Новый snapshot допускает старый 90 только при точном совпадении."""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            host, unit = self._host(root)
            source = prod.SOURCE_ROOT / "deploy"
            for target, name in (
                (unit["legacy"], "obs-chat-bot-pinned-v101.conf"),
                (unit["pinned"], "obs-chat-bot-pinned.conf"),
            ):
                shutil.copyfile(source / name, target)
            timer_guard = root / "timer-guard.conf"
            backup_guard = root / "backup-guard.conf"
            shutil.copyfile(source / "obs-chat-bot-backup-guard.conf", timer_guard)
            shutil.copyfile(source / "obs-chat-bot-backup-service-guard.conf", backup_guard)
            shutil.copyfile(source / "pinned-compose.yml", host.state_dir / "pinned-compose.yml")
            shutil.copyfile(source / "critical-compose.yml", host.state_dir / "critical-compose.yml")
            unit["runtime"].write_text(
                f"ASSISTANT_IMAGE={prep.pinned_tag(OLD_SHA)}\n"
                f"COMPOSE_FILE={host.checkout / 'docker-compose.yml'}:"
                f"{host.state_dir / 'pinned-compose.yml'}\n", encoding="utf-8",
            )
            original_run = host.run

            def installed_run(*args: str, env: dict[str, str] | None = None) -> str:
                """Добавляет ответы systemd verify и active к fixture D-Bus."""
                if args[:2] == ("systemd-analyze", "verify"):
                    return ""
                if args[:3] == ("systemctl", "show", "--property=NeedDaemonReload"):
                    return "no"
                if args == ("systemctl", "is-active", prod.SERVICE):
                    return "active"
                return original_run(*args, env=env)

            host.run = installed_run  # type: ignore[method-assign]
            with patch.object(prod, "LEGACY_PINNED_DROPIN", unit["legacy"]), patch.object(
                prod, "CHANNELS_DROPIN", unit["channels"],
            ), patch.object(prod, "PINNED_DROPIN", unit["pinned"]), patch.object(
                prod, "TIMER_GUARD", timer_guard,
            ), patch.object(prod, "BACKUP_GUARD", backup_guard), patch.object(
                host, "image", return_value={"Id": OLD_IMAGE},
            ), patch.object(host, "require_compose_pin"), patch.object(host, "require_private_pin"):
                host.installed(OLD_IMAGE, OLD_SHA)
                shutil.copyfile(source / "obs-chat-bot-pinned.conf", unit["legacy"])
                with self.assertRaises(prod.DeployError):
                    host.installed(OLD_IMAGE, OLD_SHA)
                unit["legacy"].unlink()
                # До daemon-reload старый DropInPaths всё ещё обязан закрывать допуск.
                with self.assertRaisesRegex(prod.DeployError, "Порядок systemd"):
                    host.installed(OLD_IMAGE, OLD_SHA)
                unit["replies"]["DropInPaths"] = f'{unit["channels"]} {unit["pinned"]}'
                host.installed(OLD_IMAGE, OLD_SHA)


class DeployProdTests(unittest.TestCase):
    """Проверяет отказные границы и успешное состояние контроллера."""

    def _patches(self):
        """Подменяет внешние Git/Docker операции при тесте state machine."""
        return (
            patch.object(prep, "deploy_lock", return_value=nullcontext()),
            patch.object(prep, "require_clean_checkout"),
            patch.object(prep, "require_exact_tag"),
            patch.object(prep, "build_pinned_image", return_value=(prep.pinned_tag(NEW_SHA), NEW_IMAGE)),
            patch.object(prep, "check_candidate_image"),
            patch.object(prep, "require_disk_space"),
        )

    def test_predeploy_failure_never_stops_either_route(self) -> None:
        """API/evidence/copy отказ закрывает обычный и аварийный выпуск до marker."""
        for emergency in (False, True):
            with self.subTest(emergency=emergency), TemporaryDirectory() as temporary:
                host = FakeHost(Path(temporary))
                patches = self._patches()
                with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patch.object(
                    host, "predeploy", side_effect=ValueError("missing evidence"),
                ), self.assertRaises(prod.DeployError):
                    prod.deploy(host, "v1.1.0", emergency=emergency, reason="срочно" if emergency else None)
                self.assertNotIn("marker_on", host.actions)
                self.assertNotIn("stop_both", host.actions)
                self.assertTrue(host.running)
                self.assertEqual(host.head, OLD_SHA)

    def test_last_good_and_final_runtime_drift_fail_before_marker(self) -> None:
        """Недостоверная база и смена runtime после долгой проверки не входят в critical."""
        for fault in ("last_good", "image", "revision", "pin"):
            with self.subTest(fault=fault), TemporaryDirectory() as temporary:
                host = FakeHost(Path(temporary))
                if fault == "last_good":
                    prep.write_state(host.state_dir, host.checkout, {"stage": "success"})
                else:
                    def drift():
                        """Меняет runtime после predeploy, при сохранении ready."""
                        if fault == "image":
                            host.current_image = NEW_IMAGE
                        elif fault == "pin":
                            host.pin = prep.pinned_tag(NEW_SHA)
                        else:
                            host.image = lambda ref: {"Id": OLD_IMAGE, "Config": {"Labels": {prep.OCI_REVISION: NEW_SHA}}}
                        return host.timer_state.copy()
                    host.timer_snapshot = drift
                patches = self._patches()
                with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], self.assertRaises(prod.DeployError):
                    prod.deploy(host, "v1.1.0")
                self.assertNotIn("marker_on", host.actions)
                self.assertNotIn("stop_both", host.actions)

    def test_success_then_same_version_does_not_recreate(self) -> None:
        """Успех фиксируется после двух каналов, повтор не вызывает stop/up."""
        with TemporaryDirectory() as temporary:
            host = FakeHost(Path(temporary))
            patches = self._patches()
            with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
                prod.deploy(host, "v1.1.0")
                state = prep.read_state(host.state_dir, host.checkout)
                self.assertEqual(state["stage"], "success")
                self.assertEqual(state["last_good"]["image_id"], NEW_IMAGE)
                self.assertLess(host.actions.index("restart_no"), host.actions.index("stop_both"))
                self.assertLess(host.actions.index("migrate"), host.actions.index("start_both"))
                self.assertEqual(host.policy, "unless-stopped")
                self.assertLess(host.actions.index("compose_critical"), host.actions.index("start_both"))
                self.assertLess(host.actions.index("verify_both"), host.actions.index("unit_active"))
                before = host.actions.copy()
                prod.deploy(host, "v1.1.0")
                self.assertEqual(host.actions, before)

    def test_emergency_success_records_decision_and_rejects_normal_retry(self) -> None:
        """Аварийный путь сохраняет аудит и применяет прежние pin/backup проверки."""
        with TemporaryDirectory() as temporary:
            host = FakeHost(Path(temporary))
            patches = self._patches()
            with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
                prod.deploy(host, "v1.1.0", emergency=True, reason="срочное восстановление")
                state = prep.read_state(host.state_dir, host.checkout)
                decision = state["deployment"]
                self.assertEqual((decision["initiator"], decision["reason"], decision["sha"],
                                  decision["ci_state"]),
                                 ("user (uid=1000)", "срочное восстановление", NEW_SHA, "failure"))
                self.assertEqual(state["last_good"]["kind"], "emergency")
                self.assertTrue(Path(state["last_good"]["backup_id"]).is_file())
                self.assertEqual(host.current_image, NEW_IMAGE)
                before = host.actions.copy()
                with self.assertRaises(prod.DeployError):
                    prod.deploy(host, "v1.1.0")
                self.assertEqual(host.actions, before)

    def test_emergency_selector_failure_precedes_stop(self) -> None:
        """Ошибка аварийного GitHub selector оставляет обоих ботов работающими."""
        with TemporaryDirectory() as temporary:
            host = FakeHost(Path(temporary))
            patches = self._patches()
            with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patch.object(
                host, "select_emergency", side_effect=prod.DeployError("API недоступен"),
            ):
                with self.assertRaises(prod.DeployError):
                    prod.deploy(host, "v1.1.0", emergency=True, reason="срочно")
            self.assertNotIn("stop_both", host.actions)
            self.assertEqual(host.head, OLD_SHA)
            self.assertEqual(prep.read_state(host.state_dir, host.checkout)["stage"], "failed_preflight")

    def test_emergency_requires_reason(self) -> None:
        """Пустая причина отклоняется до серверных действий."""
        with TemporaryDirectory() as temporary:
            host = FakeHost(Path(temporary))
            with self.assertRaises(prod.DeployError):
                prod.deploy(host, "v1.1.0", emergency=True, reason=" ")
            self.assertEqual(host.actions, [])

    def test_emergency_backup_and_migration_faults_keep_audit(self) -> None:
        """Аварийный допуск сохраняет backup gate, возврат двух каналов и решение."""
        for fault in ("backup", "migrate"):
            with self.subTest(fault=fault), TemporaryDirectory() as temporary:
                host = FakeHost(Path(temporary))
                patches = self._patches()
                with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patch.object(
                    prep if fault == "backup" else host,
                    "backup_sqlite" if fault == "backup" else "migrate",
                    side_effect=prod.DeployError(fault),
                ), patch.object(host, "start_both", wraps=host.start_both) as start:
                    with self.assertRaises(prod.DeployError):
                        prod.deploy(host, "v1.1.0", emergency=True, reason="срочное восстановление")
                state = prep.read_state(host.state_dir, host.checkout)
                self.assertEqual(state["stage"], "rolled_back")
                decision = state["deployment"]
                self.assertEqual((decision["initiator"], decision["reason"],
                                  decision["published_reason"], decision["sha"],
                                  decision["ci_state"], decision["published_ci_state"]),
                                 ("user (uid=1000)", "срочное восстановление", "сбой production",
                                  NEW_SHA, "failure", "pending"))
                self.assertEqual((host.head, host.current_image, host.running),
                                 (OLD_SHA, OLD_IMAGE, True))
                self.assertEqual(host.timer_state, {"enabled": True, "active": True})
                self.assertFalse((host.state_dir / "deploy-in-progress").exists())
                self.assertTrue(all(item["Image"] == OLD_IMAGE
                                    for item in host.containers().values()))
                if fault == "backup":
                    self.assertNotIn("migrate", host.actions)
                else:
                    self.assertTrue(Path(state["backup_id"]).is_file())
                start.assert_called_once_with(prep.pinned_tag(OLD_SHA), OLD_IMAGE)

    def test_emergency_failed_rollback_keeps_degraded_audit(self) -> None:
        """Отказ возврата сохраняет решение, marker и остановку обоих каналов."""
        with TemporaryDirectory() as temporary:
            host = FakeHost(Path(temporary))
            patches = self._patches()
            with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patch.object(
                host, "verify_both", side_effect=prod.DeployError("Каналы не подтверждены"),
            ):
                with self.assertRaises(prod.DeployError):
                    prod.deploy(host, "v1.1.0", emergency=True, reason="восстановить каналы")
            state = prep.read_state(host.state_dir, host.checkout)
            self.assertEqual(state["stage"], "degraded")
            self.assertEqual(state["deployment"]["reason"], "восстановить каналы")
            self.assertEqual(state["deployment"]["published_reason"], "сбой production")
            self.assertEqual(state["deployment"]["sha"], NEW_SHA)
            self.assertTrue(Path(state["backup_id"]).is_file())
            self.assertTrue((host.state_dir / "deploy-in-progress").is_file())
            self.assertFalse(any(item["State"]["Running"] for item in host.containers().values()))
            self.assertEqual(host.timer_state, {"enabled": False, "active": False})
            before = host.actions.copy()
            with patches[0], self.assertRaisesRegex(prod.DeployError, "Degraded"):
                prod.deploy(host, "v1.1.0", emergency=True, reason="повтор")
            self.assertEqual(host.actions, before)
            self.assertEqual(prep.read_state(host.state_dir, host.checkout)["deployment"],
                             state["deployment"])

    def test_emergency_new_schema_keeps_backup_and_audit(self) -> None:
        """Аварийный допуск сохраняет backup gate при новой миграции."""
        with TemporaryDirectory() as temporary:
            host = FakeHost(Path(temporary))
            migration = (host.checkout / "compadre_assistant/core/data/sqlite/migrations"
                         / "0002_new.sql")
            migration.write_text("CREATE TABLE new_table (id INTEGER);", encoding="utf-8")
            patches = self._patches()
            with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
                prod.deploy(host, "v1.1.0", emergency=True, reason="срочно")
            state = prep.read_state(host.state_dir, host.checkout)
            self.assertEqual(state["stage"], "success")
            self.assertEqual(state["deployment"]["reason"], "срочно")
            self.assertEqual((host.head, host.current_image, host.running),
                             (NEW_SHA, NEW_IMAGE, True))
            self.assertLess(host.actions.index("stop_both"), host.actions.index("migrate"))
            self.assertTrue(Path(state["backup_id"]).is_file())
            self.assertFalse((host.state_dir / "deploy-in-progress").exists())

    def test_one_channel_failure_rolls_both_back_without_database_restore(self) -> None:
        """Отказ candidate возвращает оба канала и сохраняет backup отдельно."""
        with TemporaryDirectory() as temporary:
            host = FakeHost(Path(temporary))
            host.fail_candidate = True
            patches = self._patches()
            with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
                with self.assertRaises(prod.DeployError):
                    prod.deploy(host, "v1.1.0")
            state = prep.read_state(host.state_dir, host.checkout)
            self.assertEqual(state["stage"], "rolled_back")
            self.assertEqual(host.current_image, OLD_IMAGE)
            self.assertEqual(host.head, OLD_SHA)
            self.assertTrue(host.running)
            self.assertEqual(host.timer_state, {"enabled": True, "active": True})
            self.assertFalse((host.state_dir / "deploy-in-progress").exists())
            self.assertTrue(Path(state["backup_id"]).is_file())

    def test_final_systemd_recreation_is_checked_again(self) -> None:
        """Подмена image при normal Compose start вызывает rollback до success."""
        with TemporaryDirectory() as temporary:
            host = FakeHost(Path(temporary))
            host.replace_on_activate = True
            patches = self._patches()
            with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
                with self.assertRaises(prod.DeployError):
                    prod.deploy(host, "v1.1.0")
            state = prep.read_state(host.state_dir, host.checkout)
            self.assertEqual(state["stage"], "rolled_back")
            self.assertEqual(host.current_image, OLD_IMAGE)
            self.assertEqual(host.actions.count("verify_both"), 4)

    def test_pending_migration_runs_after_verified_backup(self) -> None:
        """Новая миграция проходит после backup и до запуска candidate."""
        with TemporaryDirectory() as temporary:
            host = FakeHost(Path(temporary))
            migration = (host.checkout / "compadre_assistant/core/data/sqlite/migrations"
                         / "0002_new.sql")
            migration.write_text("CREATE TABLE new_table (id INTEGER);", encoding="utf-8")
            patches = self._patches()
            with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
                prod.deploy(host, "v1.1.0")
            state = prep.read_state(host.state_dir, host.checkout)
            self.assertEqual(state["stage"], "success")
            self.assertEqual(state["schema_before"], ["0001_initial_schema.sql"])
            self.assertEqual(state["schema_after"], ["0001_initial_schema.sql", "0002_new.sql"])
            prep.validate_schema(Path(state["backup_id"]), state["schema_before"])
            prep.validate_schema(host.checkout / "data/app.db", state["schema_after"])
            self.assertLess(host.actions.index("stop_both"), host.actions.index("migrate"))
            self.assertLess(host.actions.index("migrate"), host.actions.index("start_both"))

    def test_changed_migration_prefix_fails_before_stop(self) -> None:
        """Candidate не вправе переименовать уже применённую миграцию."""
        with TemporaryDirectory() as temporary:
            host = FakeHost(Path(temporary))
            migrations = host.checkout / "compadre_assistant/core/data/sqlite/migrations"
            (migrations / "0001_initial_schema.sql").rename(migrations / "0001_other.sql")
            (migrations / "0002_new.sql").write_text("CREATE TABLE new_table (id INTEGER);",
                                                      encoding="utf-8")
            patches = self._patches()
            with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
                with self.assertRaises(prod.DeployError):
                    prod.deploy(host, "v1.1.0")
            self.assertNotIn("stop_both", host.actions)
            self.assertNotIn("migrate", host.actions)
            self.assertEqual(prep.read_state(host.state_dir, host.checkout)["stage"], "failed_preflight")

    def test_candidate_failure_after_new_migration_stays_degraded(self) -> None:
        """После изменения схемы старый runtime не возобновляется автоматически."""
        with TemporaryDirectory() as temporary:
            host = FakeHost(Path(temporary))
            host.fail_candidate = True
            migration = (host.checkout / "compadre_assistant/core/data/sqlite/migrations"
                         / "0002_new.sql")
            migration.write_text("CREATE TABLE new_table (id INTEGER);", encoding="utf-8")
            patches = self._patches()
            with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
                with self.assertRaisesRegex(prod.DeployError, "degraded"):
                    prod.deploy(host, "v1.1.0")
            state = prep.read_state(host.state_dir, host.checkout)
            self.assertEqual(state["stage"], "degraded")
            self.assertTrue(Path(state["backup_id"]).is_file())
            self.assertTrue((host.state_dir / "deploy-in-progress").exists())
            self.assertFalse(host.running)
            self.assertEqual(host.actions.count("start_both"), 1)

    def test_backup_failure_before_new_migration_restores_old_runtime(self) -> None:
        """До запуска нового SQL отказ backup допускает возврат старого кода."""
        with TemporaryDirectory() as temporary:
            host = FakeHost(Path(temporary))
            migration = (host.checkout / "compadre_assistant/core/data/sqlite/migrations"
                         / "0002_new.sql")
            migration.write_text("CREATE TABLE new_table (id INTEGER);", encoding="utf-8")
            patches = self._patches()
            with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patch.object(
                prep, "backup_sqlite", side_effect=prod.DeployError("backup"),
            ):
                with self.assertRaises(prod.DeployError):
                    prod.deploy(host, "v1.1.0")
            state = prep.read_state(host.state_dir, host.checkout)
            self.assertEqual(state["stage"], "rolled_back")
            self.assertFalse(state["migration_attempted"])
            self.assertTrue(host.running)
            self.assertNotIn("migrate", host.actions)

    def test_new_migration_failure_without_history_row_stays_degraded(self) -> None:
        """Неуспешный мигратор не доказывает отсутствие частичного изменения."""
        with TemporaryDirectory() as temporary:
            host = FakeHost(Path(temporary))
            migration = (host.checkout / "compadre_assistant/core/data/sqlite/migrations"
                         / "0002_new.sql")
            migration.write_text("CREATE TABLE new_table (id INTEGER);", encoding="utf-8")
            patches = self._patches()
            with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patch.object(
                host, "migrate", side_effect=prod.DeployError("partial SQL"),
            ):
                with self.assertRaisesRegex(prod.DeployError, "degraded"):
                    prod.deploy(host, "v1.1.0")
            state = prep.read_state(host.state_dir, host.checkout)
            self.assertEqual(state["stage"], "degraded")
            self.assertTrue(state["migration_attempted"])
            self.assertFalse(host.running)
            self.assertTrue((host.state_dir / "deploy-in-progress").exists())

    def test_interrupted_new_migration_stays_degraded_without_history_row(self) -> None:
        """После прерывания SQL отсутствие строки migration не разрешает rollback."""
        with TemporaryDirectory() as temporary:
            host = FakeHost(Path(temporary))
            host.marker(True)
            host.stop_both()
            prep.write_state(host.state_dir, host.checkout, {
                "stage": "migration_started", "old_sha": OLD_SHA,
                "old_image_id": OLD_IMAGE, "old_tag": prep.pinned_tag(OLD_SHA),
                "schema_before": ["0001_initial_schema.sql"],
                "schema_after": ["0001_initial_schema.sql", "0002_new.sql"],
                "migration_attempted": True,
                "timer_before": {"enabled": True, "active": True},
            })
            with patch.object(prep, "deploy_lock", return_value=nullcontext()):
                with self.assertRaises(prod.DeployError):
                    prod.deploy(host, "v1.1.0")
            state = prep.read_state(host.state_dir, host.checkout)
            self.assertEqual(state["stage"], "degraded")
            self.assertFalse(host.running)
            self.assertTrue((host.state_dir / "deploy-in-progress").exists())

    def test_incomplete_switch_rolls_back_before_new_attempt(self) -> None:
        """После reboot незавершённый переход не объявляется успешным."""
        with TemporaryDirectory() as temporary:
            host = FakeHost(Path(temporary))
            host.head = NEW_SHA
            host.current_image = NEW_IMAGE
            host.pin = prep.pinned_tag(NEW_SHA)
            host.marker(True)
            host.timer_suspend()
            prep.write_state(host.state_dir, host.checkout, {
                "stage": "candidate_started", "old_sha": OLD_SHA, "old_image_id": OLD_IMAGE,
                "old_tag": prep.pinned_tag(OLD_SHA),
                "schema_before": ["0001_initial_schema.sql"],
                "timer_before": {"enabled": True, "active": True},
                "failed_version": "v1.0.1",
            })
            with patch.object(prep, "deploy_lock", return_value=nullcontext()):
                with self.assertRaises(prod.DeployError):
                    prod.deploy(host, "v1.0.1")
            self.assertEqual(prep.read_state(host.state_dir, host.checkout)["stage"], "rolled_back")
            self.assertEqual(host.current_image, OLD_IMAGE)
            self.assertTrue(prep.read_state(host.state_dir, host.checkout)["retry_after"])

    def test_changed_schema_after_reboot_stays_degraded(self) -> None:
        """Частичная миграция не вызывает restore backup или запуск старого кода."""
        with TemporaryDirectory() as temporary:
            host = FakeHost(Path(temporary))
            host.head = NEW_SHA
            host.current_image = NEW_IMAGE
            host.marker(True)
            with closing(sqlite3.connect(host.checkout / "data/app.db")) as connection:
                connection.execute("INSERT INTO schema_migrations VALUES (2, '0002_partial.sql')")
                connection.commit()
            prep.write_state(host.state_dir, host.checkout, {
                "stage": "migration_started", "old_sha": OLD_SHA, "old_image_id": OLD_IMAGE,
                "old_tag": prep.pinned_tag(OLD_SHA),
                "schema_before": ["0001_initial_schema.sql"],
                "timer_before": {"enabled": True, "active": True},
            })
            with patch.object(prep, "deploy_lock", return_value=nullcontext()):
                with self.assertRaises(prod.DeployError):
                    prod.deploy(host, "v1.0.1")
            self.assertEqual(prep.read_state(host.state_dir, host.checkout)["stage"], "degraded")
            self.assertFalse(host.running)
            self.assertEqual(host.current_image, NEW_IMAGE)
            self.assertTrue((host.state_dir / "deploy-in-progress").exists())

    def test_interrupted_preflight_restores_checkout_without_stopping_channels(self) -> None:
        """Reboot перед marker возвращает checkout, сохраняя работающие каналы."""
        with TemporaryDirectory() as temporary:
            host = FakeHost(Path(temporary))
            host.head = NEW_SHA
            prep.write_state(host.state_dir, host.checkout, {
                "stage": "ready", "old_sha": OLD_SHA, "old_image_id": OLD_IMAGE,
                "old_tag": prep.pinned_tag(OLD_SHA),
                "schema_before": ["0001_initial_schema.sql"],
                "timer_before": {"enabled": True, "active": True},
            })
            with patch.object(prep, "deploy_lock", return_value=nullcontext()):
                with self.assertRaises(prod.DeployError):
                    prod.deploy(host, "v1.0.1")
            self.assertEqual(host.head, OLD_SHA)
            self.assertTrue(host.running)
            self.assertNotIn("stop_both", host.actions)
            self.assertEqual(prep.read_state(host.state_dir, host.checkout)["stage"], "failed_preflight")

    def test_process_death_during_build_recovers_original_checkout(self) -> None:
        """Аварийное завершение после fetch оставляет rollback manifest до смены checkout."""
        with TemporaryDirectory() as temporary:
            host = FakeHost(Path(temporary))
            patches = self._patches()
            with patches[0], patches[1], patches[2], patch.object(
                prep, "build_pinned_image", side_effect=SystemExit(77),
            ), patches[4], patches[5]:
                with self.assertRaises(SystemExit):
                    prod.deploy(host, "v1.1.0")
            state = prep.read_state(host.state_dir, host.checkout)
            self.assertEqual(state["stage"], "preparing")
            self.assertEqual(state["old_sha"], OLD_SHA)
            self.assertEqual(host.head, NEW_SHA)
            with patch.object(prep, "deploy_lock", return_value=nullcontext()):
                with self.assertRaises(prod.DeployError):
                    prod.deploy(host, "v1.1.0")
            state = prep.read_state(host.state_dir, host.checkout)
            self.assertEqual(state["stage"], "failed_preflight")
            self.assertEqual(state["failed_version"], "v1.1.0")
            self.assertEqual(host.head, OLD_SHA)
            self.assertTrue(host.running)
            self.assertNotIn("stop_both", host.actions)
            before = host.actions.copy()
            with patch.object(prep, "deploy_lock", return_value=nullcontext()):
                with self.assertRaisesRegex(prod.DeployError, "временно закрыт"):
                    prod.deploy(host, "v1.1.0")
            self.assertEqual(host.actions, before)

    def test_failed_checkout_restore_keeps_recovery_manifest(self) -> None:
        """Ошибка возврата checkout не стирает manifest для следующего recovery."""
        with TemporaryDirectory() as temporary:
            host = FakeHost(Path(temporary))
            patches = self._patches()
            with patches[0], patches[1] as clean, patches[2], patch.object(
                prep, "build_pinned_image", side_effect=prod.DeployError("build"),
            ), patches[4], patches[5], patch.object(
                host, "restore_checkout", side_effect=prod.DeployError("checkout"),
            ):
                clean.side_effect = lambda _checkout, sha: (
                    None if host.head == sha else (_ for _ in ()).throw(prod.DeployError("HEAD"))
                )
                with self.assertRaises(prod.DeployError):
                    prod.deploy(host, "v1.1.0")
            state = prep.read_state(host.state_dir, host.checkout)
            self.assertEqual(state["stage"], "preparing")
            self.assertEqual(state["old_sha"], OLD_SHA)
            self.assertEqual(host.head, NEW_SHA)

    def test_backup_and_migration_faults_restore_both_channels(self) -> None:
        """Отказы после stop возвращают два старых канала и не теряют timer."""
        for fault in ("backup", "migrate"):
            with self.subTest(fault=fault), TemporaryDirectory() as temporary:
                host = FakeHost(Path(temporary))
                patches = self._patches()
                with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patch.object(
                    prep if fault == "backup" else host,
                    "backup_sqlite" if fault == "backup" else "migrate",
                    side_effect=prod.DeployError(fault),
                ):
                    with self.assertRaises(prod.DeployError):
                        prod.deploy(host, "v1.1.0")
                self.assertEqual(prep.read_state(host.state_dir, host.checkout)["stage"], "rolled_back")
                self.assertEqual(host.current_image, OLD_IMAGE)
                self.assertEqual(host.timer_state, {"enabled": True, "active": True})
                self.assertFalse((host.state_dir / "deploy-in-progress").exists())

    def test_state_write_failure_after_marker_uses_rollback(self) -> None:
        """Ошибка записи стадии после marker не оставляет один работающий канал."""
        with TemporaryDirectory() as temporary:
            host = FakeHost(Path(temporary))
            patches = self._patches()
            real_write = prep.write_state
            failed = False

            def flaky_write(state_dir, checkout, state):
                """Один раз имитирует потерю записи на границе critical."""
                nonlocal failed
                if state.get("stage") == "critical" and not failed:
                    failed = True
                    raise OSError("temporary state failure")
                real_write(state_dir, checkout, state)

            with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patch.object(
                prep, "write_state", side_effect=flaky_write,
            ):
                with self.assertRaises(prod.DeployError):
                    prod.deploy(host, "v1.1.0")
            self.assertEqual(prep.read_state(host.state_dir, host.checkout)["stage"], "rolled_back")
            self.assertEqual(host.current_image, OLD_IMAGE)
            self.assertTrue(host.running)
            self.assertFalse((host.state_dir / "deploy-in-progress").exists())

    def test_verify_pinned_exercises_two_channels_without_new_release(self) -> None:
        """Контролируемая проверка старого pin использует полный recovery path."""
        with TemporaryDirectory() as temporary:
            host = FakeHost(Path(temporary))
            with patch.object(prep, "deploy_lock", return_value=nullcontext()), patch.object(
                prep, "require_clean_checkout",
            ):
                prod.verify_pinned(host)
            self.assertEqual(prep.read_state(host.state_dir, host.checkout)["stage"], "pinned_verified")
            self.assertEqual(host.head, OLD_SHA)
            self.assertEqual(host.current_image, OLD_IMAGE)
            self.assertTrue(host.running)
            self.assertLess(host.actions.index("marker_on"), host.actions.index("stop_both"))
            self.assertEqual(host.actions.count("verify_both"), 2)
            self.assertEqual(host.timer_state, {"enabled": True, "active": True})

    def test_verify_pinned_failure_restores_old_channels(self) -> None:
        """Отказ при пробном старте старого pin приводит к полному возврату."""
        with TemporaryDirectory() as temporary:
            host = FakeHost(Path(temporary))
            original_verify = host.verify_both
            calls = 0

            def fail_once(expected_id, expected_sha, *, timeout=120):
                """Первый healthcheck падает, а rollback снова проверяет оба канала."""
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise prod.DeployError("failed health")
                original_verify(expected_id, expected_sha, timeout=timeout)

            with patch.object(prep, "deploy_lock", return_value=nullcontext()), patch.object(
                prep, "require_clean_checkout",
            ), patch.object(host, "verify_both", side_effect=fail_once):
                with self.assertRaises(prod.DeployError):
                    prod.verify_pinned(host)
            self.assertEqual(prep.read_state(host.state_dir, host.checkout)["stage"], "rolled_back")
            self.assertEqual(host.current_image, OLD_IMAGE)
            self.assertTrue(host.running)
            self.assertEqual(host.timer_state, {"enabled": True, "active": True})

    def test_restores_original_disabled_timer_state(self) -> None:
        """После выпуска таймер остаётся выключенным, если таким был до него."""
        with TemporaryDirectory() as temporary:
            host = FakeHost(Path(temporary))
            host.timer_state = {"enabled": False, "active": False}
            patches = self._patches()
            with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
                prod.deploy(host, "v1.1.0")
            self.assertEqual(host.timer_state, {"enabled": False, "active": False})

    def test_duplicate_polling_detected_without_logging_token(self) -> None:
        """Чужой контейнер с тем же токеном отклоняется до остановки."""
        with TemporaryDirectory() as temporary:
            host = prod.Host(Path(temporary) / "checkout", Path(temporary) / "state")
            own = {
                "tg_assistant": {"Id": "tg", "Config": {"Env": ["TELEGRAM_BOT_TOKEN=private-tg"]}},
                "vk_assistant": {"Id": "vk", "Config": {"Env": ["VK_BOT_TOKEN=private-vk"]}},
            }
            foreign = {"Id": "other", "Config": {"Env": ["VK_BOT_TOKEN=private-vk"]}}
            def fake_run(*args: str, env=None) -> str:
                """Возвращает синтетический Docker inspect без внешнего процесса."""
                if args == ("docker", "ps", "--no-trunc", "-q"):
                    return "tg\nvk\nother"
                if args[:2] == ("docker", "inspect"):
                    return json.dumps(foreign)
                raise AssertionError(args)
            with patch.object(host, "containers", return_value=own), patch.object(host, "run", side_effect=fake_run):
                with self.assertRaisesRegex(prod.DeployError, "Другой Docker-контейнер") as error:
                    host.require_no_duplicate_polling()
            self.assertNotIn("private-vk", str(error.exception))

    def test_migration_command_uses_candidate_image_without_env_file(self) -> None:
        """CLI миграции отделён от Compose и не получает production .env."""
        with TemporaryDirectory() as temporary:
            host = prod.Host(Path(temporary) / "checkout", Path(temporary) / "state")
            with patch.object(host, "run", return_value="") as run:
                host.migrate(NEW_IMAGE)
            args = run.call_args.args
            self.assertIn(NEW_IMAGE, args)
            self.assertIn("--network", args)
            self.assertIn("none", args)
            self.assertIn("--read-only", args)
            self.assertIn("--migrate", args)
            self.assertNotIn("--env-file", args)

    def test_real_compose_merge_sets_no_restart_during_critical(self) -> None:
        """Docker Compose действительно применяет critical override к обоим каналам."""
        if shutil.which("docker") is None:
            self.skipTest("Docker Compose недоступен")
        source = Path(__file__).resolve().parents[1]
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ("docker-compose.yml", "deploy/pinned-compose.yml",
                         "deploy/critical-compose.yml"):
                destination = root / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes((source / name).read_bytes())
            (root / ".env").write_text("APP_DEBUG=false\n", encoding="utf-8")
            environment = {key: value for key, value in os.environ.items()
                           if key.upper() in ("PATH", "SYSTEMROOT", "COMSPEC", "HOME", "USERPROFILE",
                                              "APPDATA", "LOCALAPPDATA", "HOMEDRIVE", "HOMEPATH",
                                              "TEMP", "TMP", "PROGRAMFILES", "PROGRAMDATA",
                                              "COMMONPROGRAMFILES", "DOCKER_CONFIG")}
            environment["ASSISTANT_IMAGE"] = prep.pinned_tag(NEW_SHA)
            command = ["docker", "compose", "-f", str(root / "docker-compose.yml"),
                       "-f", str(root / "deploy/pinned-compose.yml"),
                       "-f", str(root / "deploy/critical-compose.yml"),
                       "config", "--format", "json"]
            result = subprocess.run(command, cwd=root, env=environment, text=True,
                                    capture_output=True, check=False)
            if result.returncode:
                self.fail(f"Docker Compose config завершился с кодом {result.returncode}: {result.stderr}")
            config = json.loads(result.stdout)
            for name in prep.CHANNELS:
                service = config["services"][name]
                self.assertEqual(service["image"], prep.pinned_tag(NEW_SHA))
                self.assertEqual(service["pull_policy"], "never")
                self.assertEqual(service["restart"], "no")

            # Внешний COMPOSE_FILE обязан сохранять имя проекта, mounts и build context.
            environment["COMPOSE_FILE"] = os.pathsep.join((
                str(root / "docker-compose.yml"), str(root / "deploy/pinned-compose.yml"),
            ))
            pinned = subprocess.run(["docker", "compose", "config", "--format", "json"],
                                    cwd=root, env=environment, text=True, capture_output=True)
            self.assertEqual(pinned.returncode, 0, pinned.stderr)
            pinned_config = json.loads(pinned.stdout)
            base = subprocess.run(["docker", "compose", "-f", str(root / "docker-compose.yml"),
                                   "config", "--format", "json"], cwd=root, env=environment | {
                                       "COMPOSE_FILE": str(root / "docker-compose.yml"),
                                   }, text=True, capture_output=True)
            self.assertEqual(base.returncode, 0, base.stderr)
            base_config = json.loads(base.stdout)
            self.assertEqual(pinned_config["name"], base_config["name"])
            for name in prep.CHANNELS:
                self.assertEqual(pinned_config["services"][name]["volumes"],
                                 base_config["services"][name]["volumes"])
                self.assertEqual(pinned_config["services"][name]["build"],
                                 base_config["services"][name]["build"])


if __name__ == "__main__":
    unittest.main()
