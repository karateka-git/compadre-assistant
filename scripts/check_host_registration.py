"""Проверяет исходную установку на новом сервере до регистрации поколения SQLite."""

import argparse
from contextlib import closing
from dataclasses import asdict
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from scripts import deploy_attempt

from scripts import deploy_acceptance as acceptance
from scripts import deploy_prepare as prep
from scripts import deploy_prod as prod
from scripts import deployment_acceptance as records
from scripts import predeploy_compatibility as compatibility


def check_source(host: prod.Host, version: str) -> dict:
    """Сверяет опубликованный Release, работающие каналы и миграцию online-копии.

    Args:
        host: Системный адаптер целевого production VPS.
        version: Версия для первичной приёмки.

    Returns:
        Реквизиты проверенного кандидата и исходной записи GitHub.

    Raises:
        ValueError: Исходный сервер или история выпуска расходятся.
    """
    with prep.deploy_lock(host.state_dir, host.checkout):
        return _check_locked(host, version)


def _check_locked(host: prod.Host, version: str) -> dict:
    for name in ("state.json", "active-db.json", "database-compose.yml", "deploy-in-progress", "recovery-blocked.json"):
        if os.path.lexists(host.state_dir / name):
            raise ValueError("Регистрацию можно начать только на новой установке")
    selected = host.select(version)
    api = host.release_api()
    raw, status = records._latest_production(api)
    baseline, historical = records._resolve_observed_baseline(api, (raw, status))
    if (baseline.version, baseline.sha, baseline.release_id, historical.run_id,
            historical.run_attempt) != (version, selected.sha, selected.release_id,
                                        selected.run_id, selected.run_attempt):
        raise ValueError("Исходный Release не совпадает с принятой версией")
    prep.require_clean_checkout(host.checkout, selected.sha)
    prep.require_exact_tag(host.checkout, version, selected.sha, tag_object_sha=selected.tag_object_sha)
    image = prod._current_image(host)
    if host.image(image)["Config"]["Labels"].get(prep.OCI_REVISION) != selected.sha:
        raise ValueError("Образ не соответствует Release")
    names = prod._schema_names(host.checkout)
    pair = acceptance._container_identity(host, image)
    host.require_no_duplicate_polling()
    if not host.unit_active(prod.SERVICE) or host.timer_snapshot() != {"enabled": True, "active": True}:
        raise ValueError("Сервис или резервное копирование не готовы")
    fingerprint = acceptance._require_legacy_database(host, names)
    if not selected.compatibility or fingerprint != selected.compatibility.schema_fingerprint:
        raise ValueError("Схема действующей базы не соответствует CI")
    with TemporaryDirectory(dir=host.state_dir) as folder:
        copy = prep.backup_sqlite(host.checkout / "data/app.db", Path(folder) / "app.db")
        host.migrate_copy(image, Path(folder))
        prep.validate_schema(copy, names)
        with closing(compatibility.open_copy_readonly(copy)) as db:
            compatibility.require_copy_foreign_keys(db)
            if compatibility.schema_fingerprint(db) != fingerprint:
                raise ValueError("Пробная миграция изменила схему")
    if acceptance._container_identity(host, image) != pair:
        raise ValueError("Каналы изменились во время проверки")
    return {"source": asdict(baseline), "controller_sha": host.controller_sha(),
            "migration": names[-1], "image_id": image, "fingerprint": fingerprint}


def prepare_registration(host: prod.Host, version: str) -> dict:
    """Сохраняет проверенные реквизиты до переключения работающих каналов.

    Повторная подготовка сверяет источник заново под той же блокировкой.
    Несовпадение оставляет прежнюю запись для разбора оператором.

    Args:
        host: Системный адаптер целевого VPS.
        version: Версия опубликованного выпуска.

    Returns:
        Подтверждённые реквизиты этапа подготовки.
    """
    with prep.deploy_lock(host.state_dir, host.checkout):
        source = _check_locked(host, version)
        path = host.state_dir / "host-registration-prepared.json"
        if os.path.lexists(path):
            previous = prep.parse_state_object(compatibility.private_text(path))
            if previous != source:
                raise ValueError("Исходная установка изменилась после подготовки")
        else:
            prod._atomic_text(path, json.dumps(source, sort_keys=True) + "\n")
        return source

def register_local(host: prod.Host, version: str) -> dict:
    """Регистрирует работающие контейнеры с исходным app.db без их пересоздания.

    Args:
        host: Системный адаптер целевого production VPS.
        version: Версия опубликованного выпуска.

    Returns:
        Свежая техническая приёмка для независимой записи в GitHub.
    """
    with prep.deploy_lock(host.state_dir, host.checkout):
        deploy_attempt.require_unreserved(host)
        current = prep.read_state(host.state_dir, host.checkout)
        if current is not None:
            if current.get("host_registration") != records.HOST_REGISTRATION:
                raise ValueError("Сервер уже обслуживается контроллером")
            return acceptance._verify_locked(host, version, current["last_good"]["sha"])
        prepared = prep.parse_state_object(
            compatibility.private_text(host.state_dir / "host-registration-prepared.json"))
        source = _check_locked(host, version)
        if source != prepared:
            raise ValueError("Исходная установка изменилась после подготовки")
        selected = host.select(version)
        image = source["image_id"]
        tag = prep.pinned_tag(selected.sha)
        host.require_switch_rollout()
        host.installed(image, selected.sha)
        if host.controller_sha() != source["controller_sha"]:
            raise ValueError("Snapshot контроллера изменился")
        names = prod._schema_names(host.checkout)
        pair = acceptance._container_identity(host, image)
        host.verify_installed({"tag": tag, "image_id": image})
        if acceptance._container_identity(host, image) != pair:
            raise ValueError("Пара контейнеров изменилась во время регистрации")
        good = {"version": version, "sha": selected.sha, "kind": selected.kind,
                "image_id": image, "tag": tag, "ci_run_id": selected.run_id,
                "ci_run_attempt": selected.run_attempt}
        state = {"stage": "success", "host_registration": records.HOST_REGISTRATION,
                 "last_good": good, "candidate": asdict(selected) | {"image_id": image, "tag": tag},
                 "schema_after": names, "timer_before": host.timer_snapshot(),
                 "controller_sha": source["controller_sha"],
                 "host_registration_containers": {name: item[0] for name, item in pair.items()}}
        prep.write_state(host.state_dir, host.checkout, state)
        return acceptance._verify_locked(host, version, selected.sha)


def main() -> None:
    """Готовит или регистрирует исходную установку от root на production VPS."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "register"))
    parser.add_argument("version")
    args = parser.parse_args()
    print(f"host-registration action={args.action} version={args.version!r} outcome=started", file=sys.stderr)
    try:
        if os.name != "posix" or os.geteuid() != 0:
            raise ValueError("Регистрацию выполняет root на VPS")
        operation = prepare_registration if args.action == "prepare" else register_local
        result = operation(prod.Host(), args.version)
    except Exception as error:
        print(f"host-registration action={args.action} outcome=failed reason={type(error).__name__}", file=sys.stderr)
        raise
    print(json.dumps(result, sort_keys=True))
    print(f"host-registration action={args.action} outcome=success", file=sys.stderr)


if __name__ == "__main__":
    main()
