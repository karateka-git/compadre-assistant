"""Публикует приёмку уже работающего Release при смене production VPS."""

import argparse
from collections.abc import Callable
import json
import os
from pathlib import Path
import sys

from scripts import deployment_acceptance as records
from scripts.create_release_branch import EXPECTED_REPOSITORY, repository_from_origin
from scripts.github_publishing import PublishingError, PublishingGitHub
from scripts.publish_deployment_acceptance import (
    DeploymentPublishError, _OPERATION_ERRORS, _require_same_receipt, _require_trusted_author, _trusted_ci_url,
)
from scripts.publish_installation_tag import InstallationReceipt, run_vps_command
from scripts.deploy_prepare import SHA_PATTERN, VERSION_PATTERN, parse_state_object


def publish_registration(
    api: PublishingGitHub, previous_id: int, read_fresh: Callable[[], InstallationReceipt],
) -> records.AcceptedBaseline:
    """Регистрирует ту же версию по свежей приёмке с нового сервера.

    Args:
        api: GitHub-клиент владельца с правом Deployments write.
        previous_id: Явно выбранная прежняя production-запись того же Release.
        read_fresh: Чтение приёмки VPS через SSH с закреплённым ключом хоста.

    Returns:
        Точная подтверждённая регистрация для следующего полного CI.

    Raises:
        DeploymentPublishError: База, свежий runtime или ответ GitHub разошлись.
    """
    _require_trusted_author(api)
    receipt = read_fresh()
    if receipt.generation_id != "legacy":
        raise DeploymentPublishError("Регистрацию выполняют для проверенного исходного app.db")
    payload = records._expected_payload(api, receipt, registered_source=True)
    ci_url = _trusted_ci_url(api, receipt)
    raw, status = records._latest_production(api)
    if status.deployment_id == previous_id:
        base, _ = records._resolve_observed_baseline(api, (raw, status))
        if (base.sha, base.version, base.release_id) != (receipt.sha, receipt.version, receipt.release_id):
            raise DeploymentPublishError("Текущая установка не соответствует предыдущему Release")
        _require_same_receipt(read_fresh, receipt)
        if records._latest_production(api) != (raw, status):
            raise DeploymentPublishError("Production изменилась во время регистрации")
        try:
            api.post("/deployments", {
                "ref": receipt.sha, "task": records.TASK, "auto_merge": False, "required_contexts": [],
                "payload": payload, "environment": records.ENVIRONMENT,
                "description": records.HOST_REGISTRATION,
                "transient_environment": False, "production_environment": True,
            })
        except PublishingError:
            pass  # После потери ответа ищем точный результат без повторного POST.
        raw, status = records._latest_production(api)
    if (status.deployment_id == previous_id or not records._host_registration(raw)
            or raw.get("payload") != payload):
        raise DeploymentPublishError("GitHub не подтвердил точную запись регистрации")
    # Повтор завершает только эту запись, пока она остаётся последней.
    _require_same_receipt(read_fresh, receipt)
    if status.state is records.DeploymentState.MISSING:
        if records._latest_production(api) != (raw, status):
            raise DeploymentPublishError("Production изменилась перед записью результата")
        try:
            api.post(f"/deployments/{status.deployment_id}/statuses", {
                "environment": records.ENVIRONMENT, "state": "success", "auto_inactive": False,
                "description": records.HOST_REGISTRATION, "log_url": ci_url,
            })
        except PublishingError:
            pass
    current_raw, current_status = records._latest_production(api)
    # POST статуса меняет updated_at записи Deployments.
    if (current_status.deployment_id != status.deployment_id
            or not records._host_registration(current_raw) or current_raw.get("payload") != payload):
        raise DeploymentPublishError("Production изменилась перед подтверждением регистрации")
    base, _ = records._selected(api, current_raw, current_status)
    _require_same_receipt(read_fresh, receipt)
    return base


def main() -> None:
    """Получает техническую приёмку по SSH и печатает ID регистрации в GitHub."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version")
    parser.add_argument("sha")
    parser.add_argument("previous_id", type=int)
    parser.add_argument("--ssh-host", required=True)
    parser.add_argument("--known-hosts", required=True, type=Path)
    parser.add_argument("--identity", type=Path)
    args = parser.parse_args()
    if not VERSION_PATTERN.fullmatch(args.version) or not SHA_PATTERN.fullmatch(args.sha) or args.previous_id <= 0:
        parser.error("Нужны версия, полный SHA и положительный ID прежнего Deployment")

    def read_fresh() -> InstallationReceipt:
        result = run_vps_command(("sudo", "-n", "deploy-prod", args.version, "--verify-installed", args.sha),
                                 ssh_host=args.ssh_host, known_hosts=args.known_hosts, identity=args.identity,
                                 capture_output=True, timeout=240)
        value = InstallationReceipt(**parse_state_object(result.stdout))
        if (value.version, value.sha) != (args.version, args.sha):
            raise DeploymentPublishError("VPS подтвердил другую версию")
        return value

    try:
        if repository_from_origin() != EXPECTED_REPOSITORY:
            raise DeploymentPublishError("Origin не совпадает с репозиторием проекта")
        api = PublishingGitHub(EXPECTED_REPOSITORY, os.environ.get("GITHUB_TOKEN", ""))
        print(f"host-registration action=publish previous_id={args.previous_id} outcome=started", file=sys.stderr)
        base = publish_registration(api, args.previous_id, read_fresh)
    except _OPERATION_ERRORS + (TypeError, ValueError) as error:
        print(f"host-registration action=publish outcome=failed reason={error}", file=sys.stderr)
        raise SystemExit(1) from error
    print(json.dumps({"deployment_id": base.deployment_id, "status_id": base.status_id}))


if __name__ == "__main__":
    main()
