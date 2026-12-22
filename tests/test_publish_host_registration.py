"""Проверяет подтверждение регистрации по неизменным реквизитам Deployment."""

from dataclasses import asdict, replace
import unittest
from unittest.mock import Mock, patch

from scripts import deployment_acceptance as records
from scripts.publish_host_registration import publish_registration
from test_deployment_acceptance import FakeGitHub, OWNER, RECEIPT, SHA, VERSION


class PublishHostRegistrationTests(unittest.TestCase):
    """Моделирует смену updated_at после записи статуса GitHub."""

    def test_new_status_can_change_deployment_timestamp(self) -> None:
        """Новый success того же Deployment завершает первую попытку публикации."""
        api = FakeGitHub()
        api.authenticated_user = Mock(return_value=OWNER)
        api.post = Mock()
        receipt = replace(RECEIPT, generation_id="legacy")
        base = records.AcceptedBaseline(SHA, VERSION, 41, 7, 8)
        previous = (api.deployments[0], records.DeploymentRecord(7, records.DeploymentState.SUCCESS, 8))
        deployment = api.deployments[0] | {
            "id": 9, "description": records.HOST_REGISTRATION,
            "payload": {key: value for key, value in asdict(receipt).items() if key != "runtime_id"},
            "updated_at": "2026-01-02T01:00:00Z",
        }
        created = (deployment, records.DeploymentRecord(9, records.DeploymentState.MISSING, None))
        confirmed = (
            deployment | {"updated_at": "2026-01-02T01:00:01Z"},
            records.DeploymentRecord(9, records.DeploymentState.SUCCESS, 10, description=records.HOST_REGISTRATION),
        )
        with (patch.object(records, "_latest_production",
                           side_effect=[previous, previous, created, created, confirmed]),
              patch.object(records, "_resolve_observed_baseline", return_value=(base, RECEIPT)),
              patch("scripts.publish_host_registration._trusted_ci_url", return_value="https://github.com/actions")):
            result = publish_registration(api, 7, lambda: receipt)
        self.assertEqual(result, records.AcceptedBaseline(SHA, VERSION, 41, 9, 10))
        self.assertEqual([call.args[0] for call in api.post.call_args_list], ["/deployments", "/deployments/9/statuses"])
