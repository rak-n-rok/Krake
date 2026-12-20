import os
import random
from contextlib import ExitStack

from functionals.utils import (
    get_scheduling_score,
    get_other_cluster,
    DEFAULT_WAIT_DELAY,
    run,
    check_return_code,
    kubectl_cmd,
    unique_resource_name,
)
from functionals.environment import (
    TEMPLATES_PATH,
    Environment,
    create_multiple_cluster_environment,
    get_default_kubeconfig_path,
)
from functionals.resource_definitions import (
    ApplicationDefinition,
)
from functionals.resource_provider import provider, WeightedMetric

from minio import Minio


RESCHEDULING_INTERVAL = 10
# Seconds allowed for the controller to update running_on after the
# scheduler has written scheduled_to.
MIGRATION_FINISH_DELAY = 60


def test_mnist_application(k8s_clusters):
    """Exercise migration, shutdown and completion with the MNIST training job.

    1. Register two clusters with different weights for the same static
       metrics. The initial values give the second cluster the higher score.
    2. Install the shutdown script as a ConfigMap on both clusters so the
       pod can mount it at either location.
    3. Create the application with both hooks enabled. Check that Krake
       reports it running on the second cluster and wait for the pod to
       become ready there.
    4. Reverse the metric values and verify that the first cluster now
       scores higher. Wait for ``status.running_on`` to reflect the move.
    5. Wait for the complete hook to remove the application. Check that
       ``saved_model.pb`` and ``variables/variables.index`` are non-empty
       objects in the S3-compatible RustFS bucket after deletion.

    Cleanup handles any remaining application before removing the script
    ConfigMaps and unregistering the clusters.

    Args:
        k8s_clusters (list[str]): Names of the two Kubernetes clusters.
    """
    num_clusters = 2
    assert len(k8s_clusters) == num_clusters

    # The two clusters and metrics used in this test
    clusters = random.sample(k8s_clusters, num_clusters)

    gmp = provider.get_global_static_metrics_provider()
    static_metrics = random.sample(gmp.get_valued_metrics(), num_clusters)

    # 1. Set the metrics provided by the metrics provider
    static_metrics[0].value = 0.9
    static_metrics[1].value = 0.1
    gmp.set_valued_metrics(metrics=static_metrics)

    first_cluster = clusters[0]
    second_cluster = get_other_cluster(first_cluster, clusters)

    # 2. Set the metric weights for the clusters, so that cluster 2 starts higher
    # than cluster 1
    metric_weights = {
        clusters[0]: [
            WeightedMetric(static_metrics[0].metric, 1),
            WeightedMetric(static_metrics[1].metric, 10),
        ],
        clusters[1]: [
            WeightedMetric(static_metrics[0].metric, 10),
            WeightedMetric(static_metrics[1].metric, 1),
        ],
    }
    score_cluster_1 = get_scheduling_score(clusters[0], static_metrics, metric_weights)
    score_cluster_2 = get_scheduling_score(clusters[1], static_metrics, metric_weights)
    debug_info = {
        "k8sclusters": k8s_clusters,
        "metric_weights": metric_weights,
        "initial_metrics": static_metrics,
        "score_cluster_1_init": score_cluster_1,
        "score_cluster_2_init": score_cluster_2,
    }
    assert score_cluster_1 < score_cluster_2, f"debug_info: {debug_info}"

    manifest_path = os.path.join(TEMPLATES_PATH, "mnist/k8s/mnist.yaml")
    observer_schema_path = os.path.join(
        TEMPLATES_PATH, "mnist/mnist-observer-schema.yaml"
    )
    app_def = ApplicationDefinition(
        name=unique_resource_name("mnist"),
        manifest_path=manifest_path,
        hooks=["complete", "shutdown"],
        observer_schema_path=observer_schema_path,
    )

    # 3. Register both clusters with their metric weights.
    kubeconfig_paths = {
        cluster: get_default_kubeconfig_path(cluster) for cluster in clusters
    }
    environment = create_multiple_cluster_environment(
        kubeconfig_paths=kubeconfig_paths,
        metrics=metric_weights,
    )

    configmap_name = "mnist-shutdown"
    with Environment(environment), ExitStack() as cleanup:
        # Both clusters need the shutdown script until the application is gone.
        script_path = os.path.join(TEMPLATES_PATH, "mnist/mnist-shutdown.py")
        for cluster in clusters:
            kubectl = kubectl_cmd(kubeconfig_paths[cluster])
            delete = (
                f"{kubectl} delete configmap {configmap_name} --ignore-not-found=true"
            )
            deleted = check_return_code(
                f"Failed to delete {configmap_name} on {cluster}"
            )
            run(delete, condition=deleted)
            cleanup.callback(run, delete, condition=deleted)
            run(
                f"{kubectl} create configmap {configmap_name} --from-file={script_path}",
                condition=check_return_code(
                    f"Failed to create {configmap_name} on {cluster}"
                ),
            )

        cleanup.enter_context(Environment({0: [app_def]}))
        app_def.check_running_on(second_cluster, within=0)
        run(
            f"{kubectl_cmd(kubeconfig_paths[second_cluster])} wait "
            f"--for=condition=Ready pod/mnist --timeout={DEFAULT_WAIT_DELAY}s",
            condition=check_return_code("Initial MNIST pod was not ready"),
            retry=0,
            timeout=DEFAULT_WAIT_DELAY + 5,
        )

        # Change the metrics so that score of cluster 1 is higher than
        # the score of cluster 2
        static_metrics[0].value = 0.1
        static_metrics[1].value = 0.9
        gmp.update_resource(metrics=static_metrics)

        # Check the new scores and compare them
        score_cluster_1_c = get_scheduling_score(
            clusters[0], static_metrics, metric_weights
        )
        score_cluster_2_c = get_scheduling_score(
            clusters[1], static_metrics, metric_weights
        )
        debug_info = {
            "k8sclusters": k8s_clusters,
            "metric_weights": metric_weights,
            "initial_metrics": static_metrics,
            "score_cluster_1_init": score_cluster_1_c,
            "score_cluster_2_init": score_cluster_2_c,
        }
        assert score_cluster_1_c > score_cluster_2_c, f"debug_info: {debug_info}"

        # Wait until mnist is running on first_cluster, which now has the
        # higher score.
        app_def.check_running_on(
            first_cluster,
            within=RESCHEDULING_INTERVAL + MIGRATION_FINISH_DELAY,
            error_message=f"App was not running on the expected cluster "
            f"{first_cluster}. debug_info: {debug_info}",
        )

        # The complete hook removes the workload. The persisted model must
        # remain available after the pod has gone.
        app_def.check_deleted(delay=420)
        s3_client = Minio(
            "localhost:9000",
            access_key="rustfs-user",
            secret_key="rustfs-user-super-secret",
            secure=False,
        )
        bucket = "krake-ci-bucket"
        assert s3_client.bucket_exists(bucket), f"Missing bucket {bucket}"
        for key in ("saved_model.pb", "variables/variables.index"):
            assert s3_client.stat_object(bucket, key).size > 0, (
                f"Empty checkpoint: {key}"
            )
