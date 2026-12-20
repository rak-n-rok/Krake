import os.path
import random

from functionals.utils import (
    run,
    check_return_code,
    kubectl_cmd,
    DEFAULT_WAIT_DELAY,
    DEFAULT_DELETION_DELAY,
    unique_resource_name,
)
from functionals.environment import (
    CLUSTERS_CONFIGS,
    MANIFEST_PATH,
    OBSERVER_PATH,
    Environment,
)
from functionals.resource_definitions import ClusterDefinition, ApplicationDefinition


def _cluster(k8s_clusters):
    name = random.choice(k8s_clusters)
    return ClusterDefinition(
        name=name, kubeconfig_path=f"{CLUSTERS_CONFIGS}/{name}", register=True
    )


def test_complete_hook(k8s_clusters):
    """Check that a workload can complete its own Krake application.

    1. Register one randomly selected Kubernetes cluster.
    2. Create an application with the complete hook enabled. The manifest
       defines both the Deployment and the ConfigMap containing the script
       that calls the complete endpoint from inside the container.
    3. Wait for the application to disappear from the Krake API before
       teardown requests any deletion. The script can finish too quickly
       for the test to observe the intermediate RUNNING state.

    Args:
        k8s_clusters (list[str]): Names of available Kubernetes clusters.
    """
    app = ApplicationDefinition(
        name=unique_resource_name("test-hook-complete"),
        manifest_path=os.path.join(MANIFEST_PATH, "hook-complete.yaml"),
        hooks=["complete"],
    )
    with Environment({10: [_cluster(k8s_clusters)]}):
        # The application can disappear before the first RUNNING observation.
        with Environment({0: [app]}, ignore_verification=True, ignore_check=True):
            app.check_deleted(delay=DEFAULT_WAIT_DELAY + DEFAULT_DELETION_DELAY)


def test_shutdown_hook(k8s_clusters):
    """Check that an application with a shutdown hook can be deleted.

    1. Register a cluster and create an application whose manifest provides
       the Deployment, shutdown Service and ConfigMap with the hook script.
    2. Wait for the application to reach RUNNING and for the Kubernetes
       rollout to finish so the workload can receive the shutdown request.
    3. Exit the application environment to request deletion. The script
       acknowledges shutdown through the Krake API. The environment waits
       for the application to disappear before the cluster is unregistered.

    Args:
        k8s_clusters (list[str]): Names of available Kubernetes clusters.
    """
    cluster = _cluster(k8s_clusters)
    app = ApplicationDefinition(
        name=unique_resource_name("test-hook-shutdown"),
        manifest_path=os.path.join(MANIFEST_PATH, "hook-shutdown.yaml"),
        observer_schema_path=os.path.join(OBSERVER_PATH, "hook-shutdown-observer.yaml"),
        hooks=["shutdown"],
    )
    with Environment({10: [cluster]}):
        # The application owns the service and the script ConfigMap. Keep the
        # cluster registered until application deletion has completed.
        with Environment({0: [app]}):
            run(
                f"{kubectl_cmd(cluster.kubeconfig_path)} rollout status "
                f"deployment/sd-deployment --timeout={DEFAULT_WAIT_DELAY}s",
                condition=check_return_code("Shutdown deployment was not ready"),
                retry=0,
                timeout=DEFAULT_WAIT_DELAY + 5,
            )
