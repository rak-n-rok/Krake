#!/usr/bin/env python3
"""Delete OpenStack resources created by the IM E2E tests of one pipeline.

The IM E2E tests tag cluster nodes with ``krake_ci_pipeline=<CI_PIPELINE_ID>``.
IM also stores the infrastructure ID in the ``IM_INFRA_ID`` server metadata.
This script deletes the tagged servers and the networks, routers, security
groups and key pairs that belong to those infrastructures.
"""

import os
import sys

import openstack


PIPELINE_TAG = "krake_ci_pipeline"
INFRA_TAG = "IM_INFRA_ID"


def _server_metadata(server):
    """Return the metadata dictionary of an OpenStack server.

    Args:
        server: OpenStack server resource.

    Returns:
        dict: Server metadata, or an empty dictionary.
    """
    metadata = server.metadata or getattr(server, "properties", None) or {}
    return {str(key): str(value) for key, value in metadata.items()}


def _im_servers(conn):
    """Return the servers that IM created in this project.

    Args:
        conn: OpenStack SDK connection.

    Returns:
        list: Server resources that carry the IM infrastructure ID.
    """
    servers = []
    for server in conn.compute.servers(details=True):
        if _server_metadata(server).get(INFRA_TAG):
            servers.append(server)
    return servers


def _pipeline_servers(conn, pipeline_id):
    """Return the servers tagged for this pipeline.

    Args:
        conn: OpenStack SDK connection.
        pipeline_id (str): GitLab CI pipeline ID.

    Returns:
        list: Server resources tagged with the pipeline ID.
    """
    servers = []
    for server in conn.compute.servers(details=True):
        metadata = _server_metadata(server)
        if metadata.get(PIPELINE_TAG) == str(pipeline_id):
            servers.append(server)
    return servers


def _delete_servers(conn, servers):
    """Delete the given servers and wait until they are gone.

    Args:
        conn: OpenStack SDK connection.
        servers (list): Server resources to delete.
    """
    for server in servers:
        print(f"Deleting server {server.name} ({server.id})")
        conn.compute.delete_server(server.id, ignore_missing=True)
    for server in servers:
        conn.compute.wait_for_delete(server, wait=180)


def _delete_floating_ips(conn, server_ids):
    """Delete floating IPs that were attached to the given servers.

    Args:
        conn: OpenStack SDK connection.
        server_ids (set): Server IDs whose floating IPs should be released.
    """
    port_ids = set()
    for port in conn.network.ports():
        if port.device_id in server_ids:
            port_ids.add(port.id)

    for floating_ip in conn.network.ips():
        if floating_ip.port_id in port_ids:
            print(f"Deleting floating IP {floating_ip.floating_ip_address}")
            conn.network.delete_ip(floating_ip.id, ignore_missing=True)


def _delete_router(conn, router):
    """Remove router interfaces and delete the router.

    Args:
        conn: OpenStack SDK connection.
        router: Router resource to delete.
    """
    print(f"Deleting router {router.name} ({router.id})")
    for port in conn.network.ports(device_id=router.id):
        for fixed_ip in port.fixed_ips or []:
            subnet_id = fixed_ip.get("subnet_id")
            if subnet_id:
                conn.network.remove_interface_from_router(router, subnet_id=subnet_id)
    conn.network.delete_router(router.id, ignore_missing=True)


def _delete_infrastructure_networks(conn, infrastructure_ids):
    """Delete IM networks, routers and security groups of the given infrastructures.

    Args:
        conn: OpenStack SDK connection.
        infrastructure_ids (set): IM infrastructure IDs.
    """
    prefixes = tuple(
        f"im-{infrastructure_id}" for infrastructure_id in infrastructure_ids
    )

    for router in list(conn.network.routers()):
        if router.name and router.name.startswith(prefixes):
            _delete_router(conn, router)

    for network in list(conn.network.networks()):
        if network.name and network.name.startswith(prefixes):
            print(f"Deleting network {network.name} ({network.id})")
            conn.network.delete_network(network.id, ignore_missing=True)

    for security_group in list(conn.network.security_groups()):
        if security_group.name and security_group.name.startswith(prefixes):
            print(f"Deleting security group {security_group.name}")
            conn.network.delete_security_group(
                security_group.id, ignore_missing=True
            )


def _delete_keypairs(conn, keypair_names):
    """Delete the IM key pairs used by the tagged servers.

    Args:
        conn: OpenStack SDK connection.
        keypair_names (set): Key pair names to delete.
    """
    for name in keypair_names:
        if name and name.startswith("im-"):
            print(f"Deleting key pair {name}")
            conn.compute.delete_keypair(name, ignore_missing=True)


def main():
    """Delete leftover IM resources of the current CI pipeline."""
    pipeline_id = os.environ.get("CI_PIPELINE_ID")
    if not pipeline_id:
        print("CI_PIPELINE_ID is not set.")
        return 1

    conn = openstack.connect()
    servers = _pipeline_servers(conn, pipeline_id)
    if not servers:
        leftover_im_servers = _im_servers(conn)
        print(f"No IM servers tagged for pipeline {pipeline_id}.")
        if leftover_im_servers:
            names = ", ".join(
                f"{server.name} ({server.id})" for server in leftover_im_servers
            )
            print(f"IM servers still present in the project: {names}.")
        return 0

    infrastructure_ids = {
        _server_metadata(server).get(INFRA_TAG)
        for server in servers
        if _server_metadata(server).get(INFRA_TAG)
    }
    keypair_names = {server.key_name for server in servers}
    server_ids = {server.id for server in servers}

    _delete_floating_ips(conn, server_ids)
    _delete_servers(conn, servers)
    _delete_infrastructure_networks(conn, infrastructure_ids)
    _delete_keypairs(conn, keypair_names)
    return 0


if __name__ == "__main__":
    sys.exit(main())
