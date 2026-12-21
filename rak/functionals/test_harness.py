"""Cluster-independent checks of the integration test harness."""

import json
import subprocess
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from functionals import utils
from functionals.environment import Environment, create_multiple_cluster_environment
from functionals.integration import test_kubernetes_migration as migration
from functionals.integration import test_scheduling as scheduling
from functionals.resource_definitions import (
    ApplicationDefinition,
    ClusterDefinition,
    ResourceKind,
)
from functionals.resource_provider import WeightedMetric, provider


def result(code=0, body=""):
    if not isinstance(body, str):
        body = json.dumps(body)
    return subprocess.CompletedProcess([], code, stdout=body.encode())


STALL = result(1, "500 Server Error: Internal Server Error")
CONFLICT = result(1, {"status": 409, "title": "RESOURCE_ALREADY_EXISTS"})
MISSING = result(1, {"status": 404, "title": "NOT_FOUND_ERROR"})


@pytest.fixture
def cli(monkeypatch):
    """Use a virtual clock and prevent any command from reaching a real cluster."""
    clock = SimpleNamespace(now=0)
    clock.monotonic = lambda: clock.now
    clock.sleep = lambda delay: setattr(clock, "now", clock.now + delay)
    monkeypatch.setattr(utils, "time", clock)
    command = Mock()
    monkeypatch.setattr(utils.subprocess, "run", command)
    return command


@pytest.fixture
def cluster(tmp_path):
    config = tmp_path / "kubeconfig"
    config.write_text(
        "clusters: [{name: test, cluster: {server: 'https://example.test'}}]"
    )
    return ClusterDefinition("test", kubeconfig_path=str(config), register=True)


def test_registration_recovers_and_waits_for_finalizer(cli, cluster):
    cli.side_effect = [
        result(),
        STALL,
        result(body={"status": {"state": "ONLINE"}}),
        result(),
        *([result(body={"metadata": {"deleted": "pending"}})] * 50),
        MISSING,
    ]
    with Environment({10: [cluster]}, ignore_verification=True):
        assert cli.call_args_list[0].args[0][3] == "register"
        assert utils.time.now == utils.POLL_INTERVAL
    assert utils.time.now == 51 * utils.POLL_INTERVAL


@pytest.mark.parametrize("options", [{"retry": 0}, {"timeout": 0}, {"timeout": 4}])
def test_outage_never_satisfies_negative_check(cli, options):
    cli.return_value = STALL
    with pytest.raises(AssertionError, match="transient API failure"):
        utils.run(
            "krakectl get", condition=utils.check_return_code("negative", 1), **options
        )
    assert utils.time.now == options.get("timeout", 0)
    if utils.time.now:
        assert [c.kwargs["timeout"] for c in cli.call_args_list] == [4, 2]
    else:
        assert cli.call_count == 1


def test_timeout_limits_process_and_sleep(cli):
    cli.return_value = result(1)
    with pytest.raises(AssertionError, match="not ready"):
        utils.run(
            "kubectl get", condition=utils.check_return_code("not ready"), timeout=3
        )
    assert [c.kwargs["timeout"] for c in cli.call_args_list] == [3, 1]
    assert utils.time.now == 3
    cli.side_effect = subprocess.TimeoutExpired(["tool", "secret"], 1)
    with pytest.raises(AssertionError, match="command deadline") as exc:
        utils.run("tool secret", timeout=1)
    assert "secret" not in str(exc.value)


def test_foreign_conflict_never_triggers_cleanup(cli, cluster):
    cli.return_value = CONFLICT
    with pytest.raises(AssertionError, match="RESOURCE_ALREADY_EXISTS"):
        with Environment({10: [cluster], 0: [Mock()]}):
            pytest.fail("unexpected setup success")
    assert cli.call_count == 1
    assert not cluster.created


@pytest.mark.parametrize("mismatch", [None, "deleted", "labels", "server", "namespace"])
def test_retry_requires_matching_live_resource(cli, cluster, mismatch):
    metadata = {"name": cluster.name, "namespace": cluster.namespace, "labels": {}}
    with open(cluster.kubeconfig_path) as stream:
        config = yaml.safe_load(stream)
    if mismatch == "deleted":
        metadata["deleted"] = "pending"
    elif mismatch == "labels":
        metadata["labels"] = {"unexpected": "true"}
    elif mismatch == "server":
        config["clusters"][0]["cluster"]["server"] = "https://other.test"
    elif mismatch == "namespace":
        metadata["namespace"] = "other"
    existing = {"metadata": metadata, "spec": {"metrics": [], "kubeconfig": config}}
    cli.side_effect = [STALL, CONFLICT, result(body=existing)]
    if mismatch:
        with pytest.raises(AssertionError):
            cluster.register_resource(ignore_verification=True)
        assert not cluster.created
    else:
        cluster.register_resource()
        assert cluster.created
    assert cli.call_count == 3


def test_setup_failure_cleans_only_confirmed_writes(cli, cluster):
    after = Mock()
    cli.side_effect = [result(), result(body={}), result(), MISSING]
    with pytest.raises(KeyError):
        with Environment({10: [cluster], 0: [Mock()]}, after_handlers=[after]):
            pytest.fail("unexpected setup success")
    assert [call.args[0][3] for call in cli.call_args_list] == [
        "register",
        "get",
        "delete",
        "get",
    ]
    after.assert_called_once()


@pytest.mark.parametrize("body_fails", [True, False])
def test_cleanup_continues_and_preserves_primary_error(cli, cluster, body_fails):
    app = ApplicationDefinition("test", csar="https://example.test/test.csar")
    after = Mock()
    cli.side_effect = [result(), result(), RuntimeError("delete failed"), result()]
    with pytest.raises(
        RuntimeError, match="test failed" if body_fails else "delete failed"
    ):
        with Environment(
            {10: [cluster], 0: [app]},
            ignore_verification=True,
            ignore_check=True,
            after_handlers=[after],
        ):
            if body_fails:
                raise RuntimeError("test failed")
    assert cli.call_args.args[0][2:4] == ["cluster", "delete"]
    after.assert_called_once()


def test_delete_accepts_only_not_found():
    for response in (
        utils.Response('{"status": 404}', 1),
        utils.Response("Error from server (NotFound): configmaps missing", 1),
    ):
        utils.allow_404(response)
        utils.check_resource_deleted("pending")(response)
    for response in (
        utils.Response("403 for cluster-404", 1),
        utils.Response("NotFound", 0),
    ):
        with pytest.raises(AssertionError):
            utils.check_resource_deleted("pending")(response)


def test_diagnostics_omit_credentials(cli, caplog):
    cli.side_effect = [
        result(1, "500 Server Error secret"),
        result(
            body={
                "metadata": {"deleted": "pending", "finalizers": ["cascade_deletion"]},
                "spec": {"kubeconfig": {"client-key-data": "secret"}},
            }
        ),
    ]
    with pytest.raises(AssertionError, match="cascade_deletion") as exc:
        utils.run(
            "krakectl get secret",
            condition=utils.check_resource_deleted("pending"),
            timeout=3,
        )
    assert "secret" not in str(exc.value) + caplog.text


def test_cluster_error_has_details():
    with pytest.raises(RuntimeError, match="status") as exc:
        utils.check_cluster_created_and_up()(utils.Response("{}", 0))
    assert "{details}" not in str(exc.value)


def test_metric_and_label_commands_are_distinct(cluster):
    mp = provider.get_global_static_metrics_provider()
    metric = mp.get_valued_metrics()[0].metric
    constraint = f"{metric.name} is not 5"
    assert metric.mp_name == mp.name
    assert metric.name != metric.mp_metric_name
    env = create_multiple_cluster_environment(
        {cluster.name: cluster.kubeconfig_path},
        metrics={cluster.name: [WeightedMetric(metric, 15)]},
        app_name="app",
        csar="https://example.test/test.csar",
        app_metric_constraints=[constraint],
        app_cluster_constraints=["location is DE"],
    )
    cmd = env[0][0].creation_command(False)
    assert cmd[cmd.index("-M") + 1] == constraint
    assert cmd[cmd.index("-L") + 1] == "location is DE"
    register = env[10][0].register_command(False)
    i = register.index("--global-metric")
    assert register[i + 1 : i + 3] == [metric.name, "15"]


def test_shutdown_hook_requires_a_grace_period():
    app = ApplicationDefinition(
        "example", csar="https://example.test/test.csar", hooks=["complete", "shutdown"]
    )
    command = app.creation_command(False)
    assert "--hook-complete" in command
    assert int(command[command.index("--hook-shutdown") + 1]) > 0


def test_observer_waits_for_current_generation_and_ready_replicas(cli):
    deployment = {"metadata": {"generation": 2}, "spec": {"replicas": 2}}
    cli.side_effect = [
        result(body=deployment),
        result(
            body={**deployment, "status": {"observedGeneration": 1, "readyReplicas": 2}}
        ),
        result(
            body={**deployment, "status": {"observedGeneration": 2, "readyReplicas": 2}}
        ),
    ]
    expected = SimpleNamespace(desired_pods=2, running_pods=2)
    utils.run(
        "kubectl get", condition=utils.check_resource_container_health(expected, "wait")
    )
    assert cli.call_count == 3


def test_migration_rejects_only_early_bindings(monkeypatch):
    monkeypatch.setattr(migration, "time", SimpleNamespace(time=lambda: 7))
    app = Mock()
    status = {"scheduled_to": {"name": "other"}, "scheduled": "1970-01-01T00:00:09Z"}
    app.get_resource.return_value = {"status": status}
    with pytest.raises(AssertionError, match="before"):
        migration._assert_scheduled_to_until(app, "initial", until=10)
    status["scheduled"] = "1970-01-01T00:00:10+00:00"
    migration._assert_scheduled_to_until(app, "initial", until=10)


def test_offline_cluster_uses_config_name_not_path(tmp_path, monkeypatch, cli):
    config = {
        "current-context": "active",
        "contexts": [{"name": "active", "context": {"cluster": "original"}}],
        "clusters": [
            {"name": "original", "cluster": {"server": "https://example.test"}}
        ],
    }
    (tmp_path / "source").write_text(yaml.safe_dump(config))
    (tmp_path / "echo-demo.yaml").touch()
    monkeypatch.setattr(scheduling, "CLUSTERS_CONFIGS", tmp_path)
    monkeypatch.setattr(scheduling, "MANIFEST_PATH", tmp_path)

    def check_environment(resources, **kwargs):
        cluster = resources[10][0]
        with open(cluster.kubeconfig_path) as stream:
            offline = yaml.safe_load(stream)
        name = offline["clusters"][0]["name"]
        assert name == offline["contexts"][0]["context"]["cluster"]
        assert name == cluster.get_command()[4] == cluster.delete_command(False)[4]
        assert name != "original"
        assert kwargs["cluster_expected_state"] == "OFFLINE"
        assert kwargs["app_expected_state"] == "FAILED"
        app = Mock()
        app.get_resource.return_value = {"status": {"scheduled_to": None}}
        return nullcontext(SimpleNamespace(resources={ResourceKind.APPLICATION: [app]}))

    monkeypatch.setattr(scheduling, "Environment", check_environment)
    scheduling.test_cluster_not_online(["source"])
    cli.assert_not_called()
