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
from functionals.resource_provider import ValuedMetric, WeightedMetric, provider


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
    """Retry a stalled registration and wait until deletion removes the finalizer."""
    cli.side_effect = [
        MISSING,
        result(),
        STALL,
        result(body={"status": {"state": "ONLINE"}}),
        result(),
        *([result(body={"metadata": {"deleted": "pending"}})] * 50),
        MISSING,
    ]
    with Environment({10: [cluster]}, ignore_verification=True):
        assert cli.call_args_list[0].args[0][3] == "get"
        assert cli.call_args_list[1].args[0][3] == "register"
        assert utils.time.now == utils.POLL_INTERVAL
    assert utils.time.now == 51 * utils.POLL_INTERVAL


@pytest.mark.parametrize("options", [{"retry": 0}, {"timeout": 0}, {"timeout": 4}])
def test_outage_never_satisfies_negative_check(cli, options):
    """Treat an API outage as a failure even when the check expects a non-zero exit."""
    cli.return_value = STALL
    with pytest.raises(AssertionError, match="transient API failure"):
        utils.run(
            "krakectl get", condition=utils.check_return_code("negative", 1), **options
        )
    assert utils.time.now == utils.TRANSIENT_TIMEOUT


def test_transient_stall_does_not_consume_condition_timeout(cli):
    """Keep waiting for the condition after a temporary API stall ends."""
    cli.side_effect = [STALL, result(body={"status": {"state": "ONLINE"}})]
    response = utils.run(
        "krakectl get",
        condition=utils.check_cluster_created_and_up(),
        timeout=4,
    )
    assert response.returncode == 0
    assert utils.time.now == utils.POLL_INTERVAL


@pytest.mark.parametrize("options", [{"retry": 0}, {"timeout": 0}])
def test_single_observation_retries_transient_failure(cli, options):
    """Retry a temporary API stall, then accept the first successful observation."""
    cli.side_effect = [STALL, result(body={"status": {"state": "ONLINE"}})]
    response = utils.run(
        "krakectl get",
        condition=utils.check_cluster_created_and_up(),
        **options,
    )
    assert response.returncode == 0
    assert cli.call_count == 2
    assert utils.time.now == utils.POLL_INTERVAL


@pytest.mark.parametrize("options", [{"retry": 0}, {"timeout": 0}])
def test_single_observation_does_not_retry_failed_condition(cli, options):
    """Stop after one readable response when the condition itself is not met."""
    cli.return_value = result(body={"status": {"state": "PENDING"}})
    with pytest.raises(AssertionError):
        utils.run(
            "krakectl get",
            condition=utils.check_cluster_created_and_up(),
            **options,
        )
    assert cli.call_count == 1
    assert utils.time.now == 0


def test_hold_condition_observes_for_the_hold_period(cli):
    """Keep polling a stable observation until the hold period ends."""
    cli.return_value = result()
    utils.hold_condition("kubectl get", lambda response: None, hold=10)
    assert utils.time.now == 10
    assert cli.call_count == 6


def test_hold_condition_fails_when_the_observation_changes(cli):
    """Stop the hold as soon as the observed condition is no longer true."""
    cli.side_effect = [result(), result(1)]
    with pytest.raises(AssertionError, match="changed"):
        utils.hold_condition(
            "kubectl get",
            utils.check_return_code("changed"),
            hold=10,
        )
    assert utils.time.now == utils.POLL_INTERVAL


def test_timeout_limits_process_and_sleep(cli):
    """Stop retries at the deadline and keep command arguments out of timeout errors."""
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


def test_long_running_command_keeps_its_timeout(cli):
    """Run a blocking wait for the timeout requested by the caller."""
    cli.return_value = result()
    utils.run("kubectl wait", retry=0, timeout=185)
    assert cli.call_args.kwargs["timeout"] == 185


def test_transient_retry_uses_remaining_transient_budget(cli):
    """Give a retry after an API stall the remaining transient budget."""
    cli.side_effect = [STALL, result()]
    utils.run("krakectl get", timeout=3)
    assert cli.call_args_list[0].kwargs["timeout"] == 3
    retry_budget = utils.TRANSIENT_TIMEOUT - utils.POLL_INTERVAL
    assert cli.call_args_list[1].kwargs["timeout"] == retry_budget


def test_foreign_conflict_never_triggers_cleanup(cli, cluster):
    """Leave an existing cluster untouched when registration fails immediately."""
    foreign = {
        "metadata": {"name": cluster.name, "namespace": cluster.namespace, "labels": {}},
        "spec": {
            "metrics": [],
            "kubeconfig": {
                "clusters": [
                    {"name": "other", "cluster": {"server": "https://other.test"}}
                ]
            },
        },
    }
    cli.return_value = result(body=foreign)
    with pytest.raises(AssertionError, match="Conflicting resource"):
        with Environment({10: [cluster], 0: [Mock()]}):
            pytest.fail("unexpected setup success")
    assert cli.call_count == 1
    assert cli.call_args_list[0].args[0][3] == "get"
    assert not cluster.created
    assert not cluster.shared


def test_existing_cluster_is_reused_without_deletion(cli, cluster):
    """Adopt a matching registered cluster and leave it in place after the test."""
    with open(cluster.kubeconfig_path) as stream:
        config = yaml.safe_load(stream)
    existing = {
        "metadata": {
            "name": cluster.name,
            "namespace": cluster.namespace,
            "labels": {},
        },
        "spec": {"metrics": [], "kubeconfig": config},
    }
    cli.side_effect = [
        result(body=existing),
        result(body={"status": {"state": "ONLINE"}}),
    ]
    with Environment({10: [cluster]}, ignore_verification=True):
        assert cluster.shared
        assert not cluster.created
    assert [call.args[0][3] for call in cli.call_args_list] == ["get", "get"]


@pytest.mark.parametrize("mismatch", [None, "deleted", "labels", "server", "namespace"])
def test_retry_requires_matching_live_resource(cli, cluster, mismatch):
    """Reuse a retried registration when the live cluster identity matches."""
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
    cli.side_effect = [
        MISSING,
        STALL,
        CONFLICT,
        result(body=existing),
        result(),
        result(body=existing),
    ]
    if mismatch in ("deleted", "server", "namespace"):
        with pytest.raises(AssertionError):
            cluster.register_resource(ignore_verification=True)
        assert cluster.created
        assert not cluster.shared
        assert cli.call_count == 4
    else:
        cluster.register_resource(ignore_verification=True)
        assert cluster.created
        assert not cluster.shared
        assert cli.call_count == 4


def test_retry_accepts_rewritten_cluster_kubeconfig(cli, cluster):
    """Accept the kubeconfig that krakectl stores with embedded certificate data."""
    stored = {
        "clusters": [
            {
                "name": "test",
                "cluster": {
                    "server": "https://example.test",
                    "certificate-authority-data": "Y2E=",
                },
            }
        ]
    }
    existing = {
        "metadata": {"name": cluster.name, "namespace": cluster.namespace, "labels": {}},
        "spec": {"metrics": [], "kubeconfig": stored},
    }
    cli.side_effect = [MISSING, STALL, CONFLICT, result(body=existing)]
    cluster.register_resource(ignore_verification=True)
    assert cluster.created
    assert not cluster.shared


def test_setup_failure_cleans_only_confirmed_writes(cli, cluster):
    """Delete a registered cluster when later setup fails, then run the handlers."""
    after = Mock()
    cli.side_effect = [MISSING, result(), result(body={}), result(), MISSING]
    with pytest.raises(KeyError):
        with Environment({10: [cluster], 0: [Mock()]}, after_handlers=[after]):
            pytest.fail("unexpected setup success")
    assert [call.args[0][3] for call in cli.call_args_list] == [
        "get",
        "register",
        "get",
        "delete",
        "get",
    ]
    after.assert_called_once()


@pytest.mark.parametrize("body_fails", [True, False])
def test_cleanup_continues_and_preserves_primary_error(cli, cluster, body_fails):
    """Keep cleaning remaining resources and preserve the original test error."""
    app = ApplicationDefinition("test", csar="https://example.test/test.csar")
    after = Mock()
    cli.side_effect = [
        MISSING,
        result(),
        result(),
        RuntimeError("delete failed"),
        result(),
    ]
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
    """Treat only a real not-found response as a completed deletion."""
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
    """Keep kubeconfig secrets and command arguments out of failure output."""
    pending = result(
        body={
            "metadata": {"deleted": "pending", "finalizers": ["cascade_deletion"]},
            "spec": {"kubeconfig": {"client-key-data": "secret"}},
        }
    )
    cli.side_effect = [result(1, "500 Server Error secret"), pending, pending, pending]
    with pytest.raises(AssertionError, match="cascade_deletion") as exc:
        utils.run(
            "krakectl get secret",
            condition=utils.check_resource_deleted("pending"),
            timeout=3,
        )
    assert "secret" not in str(exc.value) + caplog.text


def test_cluster_error_has_details():
    """Format a cluster status error without leaving a details placeholder."""
    with pytest.raises(RuntimeError, match="status") as exc:
        utils.check_cluster_created_and_up()(utils.Response("{}", 0))
    assert "{details}" not in str(exc.value)


def test_metric_and_label_commands_are_distinct(cluster):
    """Pass metric constraints with -M and label constraints with -L."""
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
    """Create a shutdown hook with a positive grace period."""
    app = ApplicationDefinition(
        "example", csar="https://example.test/test.csar", hooks=["complete", "shutdown"]
    )
    command = app.creation_command(False)
    assert "--hook-complete" in command
    assert int(command[command.index("--hook-shutdown") + 1]) > 0


def test_observer_waits_for_current_generation_and_ready_replicas(cli):
    """Wait until the deployment reports its current generation and ready replicas."""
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
    """Reject a cluster binding that happens before the allowed scheduling time."""
    monkeypatch.setattr(migration, "time", SimpleNamespace(time=lambda: 7))
    app = Mock()
    status = {"scheduled_to": {"name": "other"}, "scheduled": "1970-01-01T00:00:09Z"}
    app.get_resource.return_value = {"status": status}
    with pytest.raises(AssertionError, match="before"):
        migration._assert_scheduled_to_until(app, "initial", until=10)
    status["scheduled"] = "1970-01-01T00:00:10+00:00"
    migration._assert_scheduled_to_until(app, "initial", until=10)


def test_offline_cluster_uses_config_name_not_path(tmp_path, monkeypatch, cli):
    """Name the offline cluster after the kubeconfig cluster, not the file path."""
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


def test_unique_resource_name_keeps_prefix_and_differs():
    """Keep the prefix and add a distinct eight-character suffix."""
    first = utils.unique_resource_name("echo-demo")
    second = utils.unique_resource_name("echo-demo")
    assert first.startswith("echo-demo-")
    assert len(first.rsplit("-", 1)[1]) == 8
    assert first != second


def test_transient_and_conflict_markers_ignore_success():
    """Recognize temporary API failures and conflicts, never a successful command."""
    stall = utils.Response("500 Server Error", 1)
    assert utils.is_transient_api_failure(stall)
    assert utils.is_transient_api_failure(utils.Response("request timed out", 1))
    assert not utils.is_transient_api_failure(utils.Response("500 Server Error", 0))
    assert not utils.is_transient_api_failure(utils.Response("not found", 1))
    conflict = utils.Response('{"title": "RESOURCE_ALREADY_EXISTS"}', 1)
    assert utils.is_resource_already_exists(conflict)
    assert not utils.is_resource_already_exists(utils.Response("{}", 0))
    assert not utils.is_resource_already_exists(stall)


def test_app_running_requires_placement():
    """Accept RUNNING only when the application has both cluster references."""
    ready = {
        "status": {
            "state": "RUNNING",
            "running_on": {"name": "cluster"},
            "scheduled_to": {"name": "cluster"},
        }
    }
    utils.check_app_created_and_up()(utils.Response(json.dumps(ready), 0))
    missing_running_on = {
        "status": {
            "state": "RUNNING",
            "running_on": None,
            "scheduled_to": {"name": "cluster"},
        }
    }
    with pytest.raises(AssertionError, match="running_on"):
        utils.check_app_created_and_up()(
            utils.Response(json.dumps(missing_running_on), 0)
        )


def test_http_code_check_reads_the_command_output():
    """Require the expected HTTP code in the command output."""
    utils.check_http_code_in_output(400)(utils.Response('{"status": 400}', 1))
    with pytest.raises(AssertionError, match="400"):
        utils.check_http_code_in_output(400)(utils.Response("updated", 0))


def test_response_summary_omits_payload():
    """Summarize status without including kubeconfig or manifest contents."""
    body = {
        "status": 409,
        "title": "RESOURCE_ALREADY_EXISTS",
        "spec": {"kubeconfig": {"client-key-data": "secret"}},
    }
    summary = utils.Response(json.dumps(body), 1).summary
    assert summary == "exit code 1, HTTP 409, RESOURCE_ALREADY_EXISTS"
    assert "secret" not in summary


def test_scheduling_score_uses_weights_and_stickiness():
    """Score a cluster from metric values and weights, then add stickiness."""
    metric = SimpleNamespace(name="metric")
    valued = [ValuedMetric(metric, 0.5)]
    weights = {"cluster": [WeightedMetric(metric, 2)]}
    assert utils.get_scheduling_score("cluster", valued, weights) == 0.5
    stuck = utils.get_scheduling_score(
        "cluster", valued, weights, scheduled_to="cluster"
    )
    assert stuck == pytest.approx((0.5 * 2 + 0.1) / (2 + 0.1))


def stored_cluster(cluster, labels=None, metrics=None, state="ONLINE"):
    with open(cluster.kubeconfig_path) as stream:
        config = yaml.safe_load(stream)
    return {
        "metadata": {
            "name": cluster.name,
            "namespace": cluster.namespace,
            "labels": labels or {},
        },
        "spec": {"metrics": metrics or [], "kubeconfig": config},
        "status": {"state": state},
    }


def test_adopted_cluster_updates_labels_when_they_differ(cli, cluster):
    """Write labels only when the stored cluster does not already have them."""
    cluster.labels = {"location": "DE"}
    cli.side_effect = [result(body=stored_cluster(cluster)), result()]
    cluster.register_resource(ignore_verification=True)
    assert [call.args[0][3] for call in cli.call_args_list] == ["get", "update"]
    assert cluster.shared
    assert not cluster.created


def test_reset_skips_a_clean_shared_cluster(cli, cluster):
    """Leave a shared cluster unchanged when labels, metrics and state already match."""
    cli.side_effect = [result(body=[]), result(body=stored_cluster(cluster))]
    cluster.reset_shared_state()
    assert [call.args[0][2:4] for call in cli.call_args_list] == [
        ["app", "list"],
        ["cluster", "get"],
    ]


def test_reset_clears_labels_on_a_dirty_shared_cluster(cli, cluster):
    """Remove leftover labels from a shared cluster before the next test."""
    dirty = stored_cluster(cluster, labels={"location": "DE"})
    cli.side_effect = [
        result(body=[]),
        result(body=dirty),
        result(),
        result(body=stored_cluster(cluster)),
        result(body=[]),
    ]
    cluster.reset_shared_state()
    assert [call.args[0][3] for call in cli.call_args_list] == [
        "list",
        "get",
        "update",
        "get",
        "list",
    ]


def test_reset_reregisters_a_cluster_that_stays_failing_metrics(cli, cluster):
    """Register the shared cluster again when metrics failure keeps it from ONLINE."""
    failing = stored_cluster(cluster, state="FAILING_METRICS")
    cli.side_effect = [
        result(body=[]),
        result(body=failing),
        result(),
        MISSING,
        MISSING,
        result(),
        result(body=stored_cluster(cluster)),
        result(body=stored_cluster(cluster)),
        result(body=[]),
    ]
    cluster.reset_shared_state()
    assert [call.args[0][3] for call in cli.call_args_list] == [
        "list",
        "get",
        "delete",
        "get",
        "get",
        "register",
        "get",
        "get",
        "list",
    ]


def test_reset_reregisters_when_the_cluster_is_missing(cli, cluster):
    """Register the shared cluster again when the reset cannot restore it."""
    cli.side_effect = [
        result(body=[]),
        MISSING,
        result(),
        MISSING,
        MISSING,
        result(),
        result(body=stored_cluster(cluster)),
        result(body=stored_cluster(cluster)),
        result(body=[]),
    ]
    cluster.reset_shared_state()
    assert [call.args[0][3] for call in cli.call_args_list] == [
        "list",
        "get",
        "delete",
        "get",
        "get",
        "register",
        "get",
        "get",
        "list",
    ]


def test_reset_waits_until_leftover_applications_are_gone(cli, cluster):
    """Keep a leftover application from reaching the next test on the same cluster."""
    leftover = [
        {
            "metadata": {"name": "echo"},
            "status": {"running_on": {"name": cluster.name}},
        }
    ]
    cli.side_effect = [
        result(body=leftover),
        result(body=[]),
        result(body=stored_cluster(cluster)),
    ]
    cluster.reset_shared_state()
    assert utils.time.now == utils.POLL_INTERVAL
    assert [call.args[0][2:4] for call in cli.call_args_list] == [
        ["app", "list"],
        ["app", "list"],
        ["cluster", "get"],
    ]


def test_reset_fails_when_an_application_stays_on_the_cluster(cli, cluster):
    """Stop the next test when an application remains bound to the cluster."""
    leftover = [
        {
            "metadata": {"name": "echo"},
            "status": {"scheduled_to": {"name": cluster.name}},
        }
    ]
    cli.return_value = result(body=leftover)
    with pytest.raises(AssertionError, match="still has applications"):
        cluster.reset_shared_state()
    assert utils.time.now == utils.DEFAULT_DELETION_DELAY
