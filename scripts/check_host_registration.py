"""Проверяет исходную установку на новом сервере до регистрации поколения SQLite."""

from contextlib import closing
from dataclasses import asdict
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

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
    for name in ("state.json", "active-db.json", "deploy-in-progress", "recovery-blocked.json"):
        if (host.state_dir / name).exists():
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
