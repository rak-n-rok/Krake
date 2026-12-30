"""This module defines E2E integration tests for the CRUD operations of actual
Kubernetes clusters using the Krake Infrastructure Controller.
"""

import os
import tempfile

import yaml
from yarl import URL

from functionals.utils import (
    run,
    check_return_code,
    check_cluster_created_and_up,
    check_resource_deleted,
    unique_resource_name,
    DEFAULT_WAIT_DELAY,
)
from functionals.environment import TOSCA_PATH

PIPELINE_TAG = "krake_ci_pipeline"


def _tosca_with_pipeline_tag(src_path):
    """Return a TOSCA file whose compute nodes carry the CI pipeline tag.

    Args:
        src_path (str): Path of the source TOSCA template.

    Returns:
        str: Path of the TOSCA file used to create or update the cluster.
    """
    pipeline_id = os.environ.get("CI_PIPELINE_ID")
    if not pipeline_id:
        return src_path

    with open(src_path) as src_file:
        template = yaml.safe_load(src_file)

    for node in template["topology_template"]["node_templates"].values():
        if node.get("type") != "tosca.nodes.indigo.Compute":
            continue
        properties = node.setdefault("properties", {})
        tags = properties.setdefault("tags", {})
        tags[PIPELINE_TAG] = pipeline_id

    tagged = tempfile.NamedTemporaryFile(
        mode="w", suffix=".yaml", prefix="im-cluster-", delete=False
    )
    with tagged:
        yaml.safe_dump(template, tagged)
    return tagged.name


def _delete_ignore_errors(command):
    """Run a krakectl delete command and ignore errors.

    Args:
        command (str): krakectl delete command.
    """
    try:
        run(command, retry=0)
    except Exception:
        pass


def _cleanup_cluster_resources(cluster_name, cloud_name, provider_name):
    """Delete the cluster, cloud and infrastructure provider.

    The cluster is deleted first. The function then waits until the cluster
    resource is gone and deletes the cloud and the infrastructure provider.
    Errors during cleanup are ignored.

    Args:
        cluster_name (str): Name of the Kubernetes cluster resource.
        cloud_name (str): Name of the cloud resource.
        provider_name (str): Name of the infrastructure provider resource.
    """
    _delete_ignore_errors(f"krakectl kube cluster delete {cluster_name}")
    try:
        run(
            f"krakectl kube cluster get {cluster_name}",
            retry=96,
            interval=5,
            condition=check_resource_deleted(
                f"The Cluster {cluster_name} has not been deleted after 8min."
            ),
        )
    except Exception:
        pass
    _delete_ignore_errors(f"krakectl infra cloud delete {cloud_name}")
    _delete_ignore_errors(f"krakectl infra provider delete {provider_name}")


def test_cluster_crud(
    im_container,
    im_container_port,
    os_auth_url,
    os_project_name,
    os_username,
    os_password,
):
    """Test Cluster CRUD operations over the krakectl CLI.

    The test method performs the following tests:

    1. Register IM Infrastructure Provider
    2. Register OpenStack IaaS Cloud
    3. Create a Cluster
    4. Wait for the actual Kubernetes cluster to be created and healthy
    5. Check the number of cluster nodes.
    6. Update a Cluster
    7. Wait for the actual Kubernetes cluster to be updated and healthy
    8. Check the number of cluster nodes.
    9. Delete a Cluster
    10. Wait for the actual Kubernetes cluster to be deleted
    11. Delete Infrastructure Provider
    12. Delete Cloud

    Args:
        im_container (str): IM container name.
        im_container_port (str): IM container port.
        os_auth_url (str): OpenStack cloud auth URL.
        os_project_name (str): OpenStack cloud project name.
        os_username (str): OpenStack cloud password auth. username.
        os_password (str): OpenStack cloud password auth. password.

    """
    cluster_manifest_path = _tosca_with_pipeline_tag(f"{TOSCA_PATH}/im-cluster.yaml")
    cluster_manifest_update_path = _tosca_with_pipeline_tag(
        f"{TOSCA_PATH}/im-cluster-scale-up.yaml"
    )
    provider_name = unique_resource_name("im-provider")
    cloud_name = unique_resource_name("os-cloud")
    cluster_name = unique_resource_name("test-cluster")

    try:
        # 1. Register IM Infrastructure Provider
        error_message = (
            f"The Infrastructure Provider {provider_name} could not be registered."
        )
        run(
            f"krakectl infra provider register --type im"
            f" --url http://{im_container}:{im_container_port}"
            f" --username test --password test {provider_name}",
            condition=check_return_code(error_message),
        )
        # 2. Register OpenStack IaaS Cloud
        # Only URL with scheme, host and port is required,
        # hence the e.g. path is removed here
        os_auth = URL(os_auth_url).origin()
        error_message = f"The Cloud {cloud_name} could not be registered."
        run(
            f"krakectl infra cloud register --type openstack --url {os_auth}"
            f" --project {os_project_name} --username {os_username}"
            f" --password {os_password} --infra-provider {provider_name}"
            f" {cloud_name}",
            condition=check_return_code(error_message),
        )
        # 3. Create a Cluster
        error_message = f"The Cluster {cluster_name} could not be created."
        run(
            f"krakectl kube cluster create -f {cluster_manifest_path} {cluster_name}",
            condition=check_return_code(error_message),
        )
        # 4. Wait for the actual Kubernetes cluster to be created and healthy
        # In a normal conditions the actual Kubernetes cluster creation
        # described by `cluster_manifest_path` TOSCA takes approximately 10min.
        # Wait up to 90 retries with 10s delay = 900s = 15min
        error_message = f"The Cluster {cluster_name} has not been created after 15min."
        cluster_details = run(
            f"krakectl kube cluster get {cluster_name} -o json",
            retry=90,
            interval=10,
            condition=check_cluster_created_and_up(
                error_message, expected_state="ONLINE"
            ),
        ).json
        # 5. Check the number of cluster nodes. Cluster should consist from
        # 1 control plane node and 1 worker node
        assert len(cluster_details["status"]["nodes"]) == 2
        # 6. Update a Cluster
        error_message = f"The Cluster {cluster_name} could not be updated."
        run(
            f"krakectl kube cluster update -f {cluster_manifest_update_path} "
            f"{cluster_name}",
            condition=check_return_code(error_message),
        )
        error_message = (
            f"The Cluster {cluster_name} did not leave ONLINE after the update."
        )

        def cluster_left_online(response):
            observed_state = response.json["status"]["state"]
            assert observed_state != "ONLINE", error_message

        run(
            f"krakectl kube cluster get {cluster_name} -o json",
            timeout=DEFAULT_WAIT_DELAY,
            condition=cluster_left_online,
        )
        # 7. Wait for the actual Kubernetes cluster to be updated and healthy
        # Adding a worker node boots a VM and runs the Kubernetes node
        # configuration, which takes a similar time as the initial creation.
        # Wait up to 90 retries with 10s delay = 900s = 15min
        error_message = f"The Cluster {cluster_name} has not been updated after 15min."
        cluster_details = run(
            f"krakectl kube cluster get {cluster_name} -o json",
            retry=90,
            interval=10,
            condition=check_cluster_created_and_up(
                error_message, expected_state="ONLINE"
            ),
        ).json
        # 8. Check the number of cluster nodes. Cluster should consist from
        # 1 control plane node and 2 worker nodes
        assert len(cluster_details["status"]["nodes"]) == 3
        # 9. Delete a Cluster
        error_message = f"The Cluster {cluster_name} could not be deleted."
        run(
            f"krakectl kube cluster delete {cluster_name}",
            condition=check_return_code(error_message),
        )
        # 10. Wait for the actual Kubernetes cluster to be deleted
        # Deletion waits until IM has removed the VMs. If a reconciliation is
        # still running, that wait includes the remaining IM operation.
        # Wait up to 96 retries with 5s delay = 480s = 8min
        error_message = f"The Cluster {cluster_name} has not been deleted after 8min."
        run(
            f"krakectl kube cluster get {cluster_name}",
            retry=96,
            interval=5,
            condition=check_resource_deleted(error_message),
        )
        # 11. Delete Infrastructure Provider
        error_message = (
            f"The Infrastructure Provider {provider_name} could not be deleted."
        )
        run(
            f"krakectl infra provider delete {provider_name}",
            condition=check_return_code(error_message),
        )
        # 12. Delete Cloud
        error_message = f"The Cloud {cloud_name} could not be deleted."
        run(
            f"krakectl infra cloud delete {cloud_name}",
            condition=check_return_code(error_message),
        )
    finally:
        _cleanup_cluster_resources(cluster_name, cloud_name, provider_name)
