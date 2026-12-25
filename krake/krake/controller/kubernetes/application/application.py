import asyncio
import base64
import logging
import json
import tempfile
import time

from contextlib import suppress
from copy import deepcopy
from functools import partial
from datetime import timedelta
import traceback
from requests.exceptions import ConnectionError
from aiohttp import ClientError, ClientResponseError, ClientConnectorError
from krake.controller.kubernetes.client import KubernetesClient

from kubernetes import config
from kubernetes.client.api import core_v1_api
from kubernetes.stream import stream
from kubernetes_asyncio.client.rest import ApiException
from typing import NamedTuple, Tuple

from yarl import URL

from krake.data.config import HooksConfiguration, ShutdownHookConfiguration
from krake.data.hooks.enums import ShutdownHookFailureStrategy

from ..hooks import listen, HookType
from krake.client.kubernetes import KubernetesApi
from krake.controller import (
    Controller,
    Reflector,
    ControllerError,
    clear_api_retry,
    is_transient_api_error,
    requeue_transient_api_error,
)
from krake.controller.kubernetes.hooks import (
    register_observer,
    unregister_observer,
    update_last_applied_manifest_from_spec,
    generate_default_observer_schema,
)
from krake.utils import now, get_kubernetes_resource_idx
from krake.data.core import ReasonCode, resource_ref, Reason
from krake.data.kubernetes import Application, ApplicationState
from ..tosca import ToscaParserException

logger = logging.getLogger(__name__)

# Seconds between two shutdown acknowledgement checks.
SHUTDOWN_POLL_INTERVAL = 1


class InvalidStateError(ControllerError):
    """Kubernetes' application is in an invalid state"""

    code = ReasonCode.INTERNAL_ERROR


class MigrationError(ControllerError):
    """Error happened during a migration call"""

    code = ReasonCode.INTERNAL_ERROR


class MaxTriesError(ControllerError):
    """Maximum tries on an action were reached"""

    code = ReasonCode.INTERNAL_ERROR


class ResourceID(NamedTuple):
    """Named tuple for identifying Kubernetes resource objects by their API
    version, kind, namespace and name.
    """

    api_version: str
    kind: str
    name: str
    namespace: str

    @classmethod
    def from_resource(cls, resource):
        """Create an identifier for the given Kubernetes resource object.

        Args:
            resource (dict): Kubernetes resource object

        Returns:
            ResourceID: Identifier for the given resource object

        """
        return cls(
            api_version=resource["apiVersion"],
            kind=resource["kind"],
            name=resource["metadata"]["name"],
            namespace=resource["metadata"].get("namespace"),
        )


class ModifiedResourceException(Exception):
    """Exception raised if the Kubernetes Controller detects that a resource has been
    modified.

    During the reconciliation loop, the Controller compares the observed fields of the
    last_applied_manifest and the last_observed_manifest. This Exception is used
    internally by the ResourceDelta.calculate method to notify that a modification has
    been detected.
    """


class ResourceDelta(NamedTuple):
    """Description of the difference between the resource of two Kubernetes
    application.

    Resources are identified by :class:`ResourceID`. Resources with the same
    ID will be compared by their content.

    Attributes:
        new (Tuple[dict, ...]): Resources that are new in the specification
            and not in the status.
        deleted (Tuple[dict, ...]): Resources that are not in the
            specification but in the status.
        modified (Tuple[dict, ...]): Resources that are in the specification
            and the status but the resource content differs.

    """

    new: Tuple[dict, ...]
    deleted: Tuple[dict, ...]
    modified: Tuple[dict, ...]

    @classmethod
    def _calculate_modified_dict(cls, observed, desired, current):
        """Together with :func:`_calculate_modified_list``, this function is called
        recursively to check if the observed fields of a resource have been modified
        (difference between desired and current)

        Args:
            observed (dict): partial ``observer_schema`` of a resource
            desired (dict): partial ``last_applied_manifest`` of a resource
            current (dict): partial ``last_observed_manifest`` of a resource

        Raises:
            ModifiedResourceException: If there exists a difference in the observed
                valued between the desired and the current resource

        This function go through all observed fields, and check their value in the
        desired and current dictionary

        """
        for key, value in observed.items():

            if key not in current:
                # If the key is observed but not in the current dictionary, we
                # should trigger an update of the resource to get its value from the
                # Kubernetes API.
                raise ModifiedResourceException(f"{key} not in current resource")

            if key not in desired:
                # If the key is observed but not in the desired dictionary, we
                # should trigger an update of the resource to get its value from the
                # Kubernetes API.
                raise ModifiedResourceException(f"{key} not in desired resource")

            else:
                if isinstance(value, dict):
                    cls._calculate_modified_dict(
                        observed[key], desired[key], current[key]
                    )
                elif isinstance(value, list):
                    cls._calculate_modified_list(
                        observed[key], desired[key], current[key]
                    )
                else:
                    # The response from Kubernetes API does not contain a namespace
                    # field when the non-namespaced resource is observed. The infinite
                    # loop may occur when the end-user wrongly defines the namespace
                    # field in non-namespaced resource or in its custom observer schema.
                    # Hence, we should skip the comparison of field namespace for
                    # non-namespaced resources.
                    if key == "namespace" and current[key] is None:
                        continue

                    if desired[key] != current[key]:
                        raise ModifiedResourceException(
                            f"{key} differs from the desired value"
                        )

    @classmethod
    def _calculate_modified_list(cls, observed, desired, current):
        """Together with :func:`_calculate_modified_dict``, this function is called
        recursively to check if the observed fields of a resource have been modified
        (difference between desired and current)

        Args:
            observed (list): partial ``observer_schema`` of a resource
            desired (list): partial ``last_applied_manifest`` of a resource
            current (list): partial ``last_observed_manifest`` of a resource

        Raises:
            ModifiedResourceException: If there exists a difference in the observed
                valued between the desired and the current resource

        This function go through all observed fields, and check their value in the
        desired and current list

        """
        for idx, value in enumerate(observed[:-1]):

            # Logical XOR
            if (idx >= len(current)) != (idx >= len(desired)):
                # If an observed element is present in only one of the dictionary,
                # we consider the list as modified.
                raise ModifiedResourceException(
                    "Observed element not present in one of the manifest"
                )

            elif idx < len(current) and idx < len(desired):

                if isinstance(value, dict):
                    cls._calculate_modified_dict(
                        observed[idx], desired[idx], current[idx]
                    )
                elif isinstance(value, list):
                    cls._calculate_modified_list(
                        observed[idx], desired[idx], current[idx]
                    )
                else:
                    if desired[idx] != current[idx]:
                        raise ModifiedResourceException(
                            f"index {idx} differs from the desired value"
                        )

        # Check current list length against authorized list length
        if (
            current[-1]["observer_schema_list_current_length"]
            < observed[-1]["observer_schema_list_min_length"]
            or current[-1]["observer_schema_list_current_length"]
            > observed[-1]["observer_schema_list_max_length"]
        ):
            raise ModifiedResourceException("Invalid observed list length")

    @classmethod
    def calculate(cls, app):
        """Calculate the difference between the resources in the specification
        and the status of the given application.

        Args:
            app (krake.data.kubernetes.Application): Kubernetes application

        Returns:
            ResourceDelta: Difference in resources between specification and
            status.

        This function loops over all observed resources:
        - If the resource is not present in the last_observed_manifest, it has to be
        created.
        - If the resource is present in both last_applied_manifest and
        last_observed_manifest, then the function checks if it has been modified.

        Finally, if a resource is present in last_observed_manifest but not in the
        observer_schema, it should be deleted.

        """

        new = []
        deleted = []
        modified = []

        for desired_resource in app.status.last_applied_manifest:
            observed_idx = get_kubernetes_resource_idx(
                app.status.mangled_observer_schema, desired_resource
            )
            observed_resource = app.status.mangled_observer_schema[observed_idx]

            current_resource = None
            with suppress(IndexError):

                current_idx = get_kubernetes_resource_idx(
                    app.status.last_observed_manifest, desired_resource
                )
                current_resource = app.status.last_observed_manifest[current_idx]
                # The response from Kubernetes API does not contain a namespace
                # field when the non-namespaced resource is observed. The infinite
                # loop may occur when the end-user wrongly defines the namespace
                # field in non-namespaced resource or in its custom observer schema.
                # Hence, we should evaluate if the observed resource is namespace-scoped
                # first and if so, we should compare also namespace of the resource.
                if current_resource["metadata"].get("namespace") is not None:
                    current_resource = None
                    current_idx = get_kubernetes_resource_idx(
                        app.status.last_observed_manifest, desired_resource, True
                    )
                    current_resource = app.status.last_observed_manifest[current_idx]

            if not current_resource:
                # If the resource is not present in the last_observed_manifest, it has
                # to be created.
                new.append(desired_resource)
            else:
                # If the resource is present in both last_applied_manifest and
                # last_observed_manifest, check if it has been modified.
                try:
                    cls._calculate_modified_dict(
                        observed_resource, desired_resource, current_resource
                    )
                except ModifiedResourceException as err:
                    metadata = desired_resource.get("metadata") or {}
                    logger.debug(
                        "Observed %s %s differs from the applied manifest: %s",
                        desired_resource.get("kind"),
                        metadata.get("name"),
                        err,
                    )
                    modified.append(desired_resource)

        # Check if there are resources which were previously created (i.e. present in
        # last_observed_manifest) and which should be deleted (not present in
        # last_applied_manifest nor observer_schema)
        for current_resource in app.status.last_observed_manifest:
            # Check namespace only if the observed resource is namespace-scoped.
            check_namespace = (
                True
                if current_resource["metadata"].get("namespace") is not None
                else False
            )
            try:
                get_kubernetes_resource_idx(
                    app.status.last_applied_manifest, current_resource, check_namespace
                )
            except IndexError:
                deleted.append(current_resource)

        return cls(new=tuple(new), deleted=tuple(deleted), modified=tuple(modified))

    def __bool__(self):
        return any([self.new, self.deleted, self.modified])


class KubernetesApplicationController(Controller):
    """Controller responsible for :class:`krake.data.kubernetes.Application` resources.
    The controller manages Application resources in "SCHEDULED" and "DELETING" state.

    Attributes:
        kubernetes_api (KubernetesApi): Krake internal API to connect to the
            "kubernetes" API of Krake.
        application_reflector (Reflector): reflector for the Application resource of the
        "kubernetes" API of Krake.
        worker_count (int): the amount of worker function that should be run as
            background tasks.
        hooks (krake.data.config.HooksConfiguration): configuration to be used by the
            hooks supported by the controller.
        observer_time_step (float): for the Observers: the number of seconds between two
            observations of the actual resource.
        observers (dict[str, (Observer, Coroutine)]): mapping of all Application
            resource' UID to their respective Observer and task responsible for the
            Observer.
            The signature is: ``<uid> --> <observer>, <reference_to_observer's_task>``.

    Args:
        api_endpoint (str): URL to the API
        loop (asyncio.AbstractEventLoop, optional): Event loop that should be
            used.
        ssl_context (ssl.SSLContext, optional): if given, this context will be
            used to communicate with the API endpoint.
        debounce (float, optional): value of debounce for the :class:`WorkQueue`.
        worker_count (int, optional): the amount of worker function that should be
            run as background tasks.
        time_step (float, optional): for the Observers: the number of seconds between
            two observations of the actual resource.
        migration_max_retries (int): maximum number of retries if a migration fails
        migration_timeout (int): timeout to calculate the next scheduling after
            the failure of a migration
        client_ca (str, optional): path to the Krake CA certificate injected
            into complete and shutdown hook secrets.
    """

    def __init__(
        self,
        api_endpoint,
        worker_count=10,
        loop=None,
        ssl_context=None,
        debounce=0,
        hooks=None,
        time_step=2,
        migration_max_retries=10,
        migration_timeout=60,
        client_ca=None,
    ):
        super().__init__(
            api_endpoint, loop=loop, ssl_context=ssl_context, debounce=debounce
        )
        self.kubernetes_api: KubernetesApi = None
        self.application_reflector = None

        self.worker_count = worker_count
        self.hooks: HooksConfiguration = hooks
        self.client_ca = client_ca
        self.check_external_endpoint()

        self.observer_time_step = time_step
        self.observers = {}

        self.migration_max_retries = migration_max_retries
        self.migration_timeout = migration_timeout

    def check_external_endpoint(self):
        """Ensure the scheme in the external endpoint (if provided) is matching the
        scheme used by the Krake API ("https" or "http" if TLS is enabled or disabled
        respectively).

        If they are not, a warning is logged and the scheme is replaced in the endpoint.
        """
        if not self.hooks or not self.hooks.complete.external_endpoint:
            return

        endpoint_url = URL(self.hooks.complete.external_endpoint)
        scheme = endpoint_url.scheme

        if scheme == "https" and self.ssl_context is None:
            logger.warning(
                "The scheme of the 'complete' hook external endpoint is set to 'https'"
                " even though TLS is disabled. Forcing the usage of 'http'."
            )
            scheme = "http"
        if scheme == "http" and self.ssl_context is not None:
            logger.warning(
                "The scheme of the 'complete' hook external endpoint is set to 'http'"
                " even though TLS is enabled. Forcing the usage of 'https'."
            )
            scheme = "https"

        final_url = str(endpoint_url.with_scheme(scheme))
        self.hooks.complete.external_endpoint = final_url

    @staticmethod
    def _manifest_dict(manifest):
        """Return a manifest as a dictionary.

        Args:
            manifest (dict or serializable): Kubernetes object from the
                application specification.

        Returns:
            dict: mapping representation of the manifest.
        """
        if isinstance(manifest, dict):
            return manifest
        if hasattr(manifest, "serialize"):
            return manifest.serialize()
        return {}

    @staticmethod
    def _writable_volume_names(manifest):
        """Return volume names whose data must be copied during migration."""
        names = set()
        for volume in manifest.get("spec", {}).get("volumes", []) or []:
            if not isinstance(volume, dict):
                continue
            if any(
                key in volume
                for key in ("emptyDir", "persistentVolumeClaim", "hostPath")
            ):
                names.add(volume.get("name"))
        return names

    @staticmethod
    def check_for_volumes(app):
        """Return whether the application mounts a volume with migratable data.

        Migratable volumes are emptyDir, persistentVolumeClaim and hostPath.
        ConfigMaps, Secrets and projected volumes are created again from the
        manifest on the target cluster.
        """
        for manifest in app.spec.manifest:
            try:
                manifest = KubernetesApplicationController._manifest_dict(manifest)
                writable = KubernetesApplicationController._writable_volume_names(
                    manifest
                )
                for container in manifest.get("spec", {}).get("containers", []):
                    for mount in container.get("volumeMounts", []) or []:
                        if mount.get("name") in writable:
                            return True
            except Exception:
                continue
        return False

    @staticmethod
    def get_volume_paths(app):
        paths = []
        for manifest in getattr(app.spec, "manifest", []):
            try:
                containers = getattr(manifest.spec, "containers", [])
                for container in containers:
                    volume_mounts = getattr(container, "volumeMounts", [])
                    for vm in volume_mounts:
                        mount_path = getattr(vm, "mountPath", None)
                        if mount_path:
                            paths.append(mount_path)
            except Exception:
                continue
        return paths

    @staticmethod
    def scheduled_or_deleting(app):
        """Check if a resource should be accepted or not by the Controller to be
        handled.

        Args:
            app (krake.data.kubernetes.Application): the Application to check.

        Returns:
            bool: True if the Application should be handled, False otherwise.

        """
        # Always cleanup deleted applications even if they are in FAILED state.
        if app.metadata.deleted:
            if (
                app.metadata.finalizers
                and app.metadata.finalizers[-1] == "kubernetes_resources_deletion"
            ):
                logger.debug(f"{app.metadata.name}: Accept deletion")
                return True

            logger.debug(
                f"{app.metadata.name} Reject deletion due to " f"missing finalizer"
            )
            return False

        # Ignore all other failed application
        if app.status.state == ApplicationState.FAILED:
            logger.debug(f"{app.metadata.name}: Reject failed app")
            return False

        # Accept only scheduled applications. Forces the Applications to be first
        # handled by the Scheduler, before the KubernetesController applies its
        # decision.
        if (
            app.status.kube_controller_triggered
            and app.status.kube_controller_triggered >= app.metadata.modified
        ):
            logger.debug(f"{app.metadata.name}: Accept scheduled app")
            return True

        logger.debug(f"{app.metadata.name}: Reject app")
        return False

    async def list_app(self, app):
        """Accept the Applications that need to be managed by the Controller on listing
        them at startup. Starts the observer for the Applications with actual resources.

        Args:
            app (krake.data.kubernetes.Application): the Application to accept or not.

        """
        if app.status.running_on:
            if app.metadata.uid in self.observers:
                # If an observer was started before, stop it
                await unregister_observer(self, app)
            # Start an observer only if an actual resource exists on a cluster
            await register_observer(self, app)

        await self.simple_on_receive(app, self.scheduled_or_deleting)

    async def prepare(self, client):
        assert client is not None
        self.client = client
        self.kubernetes_api = KubernetesApi(self.client)

        for i in range(self.worker_count):
            self.register_task(self.handle_resource, name=f"worker_{i}")

        receive_app = partial(
            self.simple_on_receive, condition=self.scheduled_or_deleting
        )
        self.application_reflector = Reflector(
            listing=self.kubernetes_api.list_all_applications,
            watching=self.kubernetes_api.watch_all_applications,
            on_list=self.list_app,
            on_add=receive_app,
            on_update=receive_app,
            resource_plural="Kubernetes Applications",
        )
        self.register_task(self.application_reflector, name="Application_Reflector")

    async def cleanup(self):
        self.application_reflector = None
        self.kubernetes_api = None

        # Stop the observers
        for _, task in self.observers.values():
            task.cancel()

        for _, task in self.observers.values():
            with suppress(asyncio.CancelledError):
                await task

        self.observers = {}

    async def on_status_update(self, app):
        """Called when an Observer noticed a difference of the status of an application.
        Request an update of the status on the API.

        Args:
            app (krake.data.kubernetes.Application): the Application whose
            status has been updated or

        Returns:
            krake.data.kubernetes.Application: the updated Application sent by the API.

        """
        logger.debug(
            "resource %s is different, request update of status \
            on the API",
            resource_ref(app),
        )

        # The Application needs to be processed (thus accepted) by the Kubernetes
        # Controller
        app.status.kube_controller_triggered = now()
        assert app.metadata.modified is not None

        app = await self.kubernetes_api.update_application_status(
            namespace=app.metadata.namespace,
            name=app.metadata.name,
            body=app,
        )
        return app

    async def handle_resource(self, run_once=False):
        """Infinite loop which fetches and hand over the resources to the right
        coroutine. The specific exceptions and error handling have to be added here.

        This function is meant to be run as background task. Lock the handling of a
        resource with the :attr:`lock` attribute.

        Args:
            run_once (bool, optional): if True, the function only handles one resource,
                then stops. Otherwise, continue to handle each new resource on the
                queue indefinitely.

        """
        while True:
            key, app = await self.queue.get()
            try:
                await self.resource_received(app)
                clear_api_retry(self.api_retries, key)
            except (ClientConnectorError, ApiException) as error:
                app.status.reason = Reason(
                    code=ReasonCode.KUBERNETES_ERROR, message=str(error)
                )
                app.status.state = ApplicationState.FAILED

                await self.kubernetes_api.update_application_status(
                    namespace=app.metadata.namespace,
                    name=app.metadata.name,
                    body=app,
                )
            except ControllerError as error:
                app.status.reason = Reason(code=error.code, message=error.message)
                app.status.state = ApplicationState.FAILED

                await self.kubernetes_api.update_application_status(
                    namespace=app.metadata.namespace,
                    name=app.metadata.name,
                    body=app,
                )
            # If TOSCA or CSAR is defined by a URL, the ConnectionError could be raised.
            except (ToscaParserException, ConnectionError) as error:
                app.status.reason = Reason(
                    code=ReasonCode.INVALID_TOSCA_MANIFEST, message=str(error)
                )
                app.status.state = ApplicationState.FAILED

                await self.kubernetes_api.update_application_status(
                    namespace=app.metadata.namespace,
                    name=app.metadata.name,
                    body=app,
                )
            except ClientResponseError as err:
                await requeue_transient_api_error(
                    self.queue,
                    self.api_retries,
                    key,
                    app,
                    err,
                    lambda: self.kubernetes_api.read_application_async(
                        namespace=app.metadata.namespace,
                        name=app.metadata.name,
                    ),
                )
            finally:
                await self.queue.done(key)
            if run_once:
                break  # TODO: should we keep this? Only useful for tests

    async def resource_received(self, app: Application, start_observer=True):
        logger.debug(f"received {app}")

        copy: Application = deepcopy(app)
        if copy.metadata.deleted:
            # Delete the Application
            try:
                if (
                    "shutdown" in copy.spec.hooks
                    and copy.status.state is ApplicationState.WAITING_FOR_CLEANING
                ):
                    logging.debug(f"{app.metadata.name} shut down")
                    await self._trigger_application_shutdown_async(copy)

                elif (
                    # Don't need to check for shutdown hook here, since the state
                    # READY_FOR_ACTION is only set
                    copy.status.state is ApplicationState.READY_FOR_ACTION
                    or "shutdown" not in copy.spec.hooks
                ):
                    await listen.hook(
                        HookType.ApplicationPreDelete,
                        controller=self,
                        resource=copy,
                        start=start_observer,
                    )
                    logging.debug(f"{app.metadata.name} delete")
                    await self._delete_application_async(copy)
                    await listen.hook(
                        HookType.ApplicationPostDelete,
                        controller=self,
                        app=copy,
                        start=start_observer,
                    )

            except ClientResponseError as err:
                if err.status == 404:
                    return
                raise
        elif (
            copy.status.running_on
            and copy.status.running_on != copy.status.scheduled_to
        ):
            if (
                "shutdown" in copy.spec.hooks
                and copy.status.state is not ApplicationState.READY_FOR_ACTION
            ):
                logger.debug(
                    f"{app.metadata.name} shutdown due to "
                    f"running_on != scheduled_to"
                )
                if copy.status.state in [
                    ApplicationState.RUNNING,
                    ApplicationState.RECONCILING,
                ]:
                    copy.status.state = ApplicationState.WAITING_FOR_CLEANING
                    await self.kubernetes_api.update_application_status(
                        namespace=copy.metadata.namespace,
                        name=copy.metadata.name,
                        body=copy,
                    )

                if copy.status.state is ApplicationState.WAITING_FOR_CLEANING:
                    await self._trigger_application_shutdown_async(copy)

            # elif copy.status.state is ApplicationState.FAILED:
            #     logger.debug("No migration possible since the app is in %r",
            #                  app.status.state)
            elif (
                # Don't need to check for shutdown hook here, since the state
                # READY_FOR_ACTION is only set
                copy.status.state is ApplicationState.READY_FOR_ACTION
                or "shutdown" not in copy.spec.hooks
            ):
                logger.debug(f"{app.metadata.name} migrating")
                # Migrate the Application
                await listen.hook(
                    HookType.ApplicationPreMigrate,
                    controller=self,
                    resource=copy,
                    start=start_observer,
                )
                if self.check_for_volumes(app=copy):
                    await self._migrate_application_with_volumes(copy)
                else:
                    await self._migrate_application(copy)
                await listen.hook(
                    HookType.ApplicationPostMigrate,
                    controller=self,
                    resource=copy,
                    start=start_observer,
                )
        else:
            logger.debug(f"{app.metadata.name} reconciling")
            # Reconcile the Application
            await listen.hook(
                HookType.ApplicationPreReconcile,
                controller=self,
                resource=copy,
                start=start_observer,
            )
            await self._reconcile_application(copy)
            await listen.hook(
                HookType.ApplicationPostReconcile,
                controller=self,
                resource=copy,
                start=start_observer,
            )

    async def _delete_application_async(self, app: Application):
        # FIXME: during its deletion, an Application is updated, and thus put into the
        #  queue again on the controller to be deleted. After deletion, the Application
        #  is released from the active resources of the queue, and the updated resource
        #  is handled again. However, there are no actual resource anymore, as they have
        #  been deleted. To prevent this, the worker verifies that the Application is
        #  not deleted yet before attempting to delete it.

        try:
            # Transition into "DELETING" state
            app.status.state = ApplicationState.DELETING

            await self.kubernetes_api.update_application_status(
                namespace=app.metadata.namespace, name=app.metadata.name, body=app
            )
        except ClientResponseError as err:
            if err.status == 404:
                return
            raise

        logger.info(f"{app.metadata.name} delete")

        await self._delete_manifest_async(app)

        # Remove finalizer
        finalizer = app.metadata.finalizers.pop(-1)
        assert finalizer == "kubernetes_resources_deletion"

        # Save status changes
        await self.kubernetes_api.update_application_status(
            namespace=app.metadata.namespace, name=app.metadata.name, body=app
        )

        # Update owners and finalizers
        await self.kubernetes_api.update_application(
            namespace=app.metadata.namespace, name=app.metadata.name, body=app
        )

    async def _delete_manifest_async(self, app: Application):
        # Delete Kubernetes resources if the application was bound to a
        # cluster and there were Kubernetes resources created.
        if app.status.running_on and app.status.last_observed_manifest:
            cluster = await self.kubernetes_api.read_cluster(
                namespace=app.status.running_on.namespace,
                name=app.status.running_on.name,
            )
            # Loop over a copy of the `last_observed_manifest` as we modify delete
            # resources from the dictionary in the ResourcePostDelete hook
            last_observed_manifest_copy = deepcopy(app.status.last_observed_manifest)
            async with KubernetesClient.for_cluster(cluster) as kube:
                for resource in last_observed_manifest_copy:
                    await listen.hook(
                        HookType.ResourcePreDelete,
                        app=app,
                        cluster=cluster,
                        resource=resource,
                        controller=self,
                    )
                    resp = await kube.delete_async(resource)
                    await listen.hook(
                        HookType.ResourcePostDelete,
                        app=app,
                        cluster=cluster,
                        resource=resource,
                        response=resp,
                    )

        if app.status.running_on and app.status.running_on in app.metadata.owners:
            app.metadata.owners.remove(app.status.running_on)

        # Clear manifest in status
        app.status.running_on = None

    # region Application shutdown
    async def _trigger_application_shutdown_async(self, app: Application):
        """Mark application as shutting down and run application shutdown
        inside coroutine without awaiting

        Args:
            app (Application): application to shutdown

        """

        # Application is already shutting down
        if app.status.shutdown_grace_period is not None:
            return

        app.status.shutdown_grace_period = now() + timedelta(
            seconds=(
                app.spec.shutdown_grace_time
                if app.spec.shutdown_grace_time is not None
                else self.hooks.shutdown.timeout
            )
        )
        await self.kubernetes_api.update_application_status(
            namespace=app.metadata.namespace,
            name=app.metadata.name,
            body=app,
        )

        asyncio.create_task(self._shutdown_task_async(app))

    async def _shutdown_task_async(self, app: Application):
        """Excecutes the application shutdown and the configured failure strategy
        in case of failure

        Args:
            app (Application): application to shutdown

        """
        try:
            if not await self._run_app_shutdown_async(app):
                await self._handle_shutdown_failure_async(app)
        except Exception:
            logger.error(traceback.format_exc())
        finally:
            app.status.shutdown_grace_period = None

    async def _run_app_shutdown_async(self, app: Application) -> bool:
        """Calls the application shutdown route and checks for success. This process
        is repeated until the app was sucessfully shutdown or the specified number of
        maximum retries was reached.

        Args:
            app (Application): application to shutdown

        Returns:
            bool: True if the Application was shutdown, False otherwise.
        """

        shutdown_hook_config: ShutdownHookConfiguration = self.hooks.shutdown

        # use global configuration if no local failure_retry_count for app was set
        failure_retry_count = (
            shutdown_hook_config.failure_retry_count
            if app.spec.shutdown_retry_count is None
            else app.spec.shutdown_retry_count
        )

        max_shutdown_count = failure_retry_count + 1
        executed_shutdowns_count = 0

        while executed_shutdowns_count < max_shutdown_count:
            try:
                logger.info(
                    f"Attempting shutdown of application {app.metadata.name!r}"
                    f" ({executed_shutdowns_count + 1}/{max_shutdown_count})"
                )

                if app.status.state in [
                    ApplicationState.DEGRADED,
                    ApplicationState.FAILED,
                ]:
                    return False

                cluster = await self.kubernetes_api.read_cluster(
                    namespace=app.status.running_on.namespace,
                    name=app.status.running_on.name,
                )
                async with KubernetesClient.for_cluster(cluster) as kube:
                    await kube.shutdown_async(app)

                if await self._check_shutdown_success_async(app):
                    logger.info(
                        f"Successful graceful shutdown of application"
                        f" {app.metadata.name!r}"
                    )
                    return True

            except Exception:
                logger.error(
                    "Unknown error occured during graceful shutdown of"
                    f"application {app.metadata.name!r}"
                )
                logger.error(traceback.format_exc())
            finally:
                executed_shutdowns_count += 1

        return False

    async def _handle_shutdown_failure_async(self, app: Application):
        logger.error(
            "Graceful shutdown of application %r failed."
            " View the logs of the application for more information.",
            app.metadata.name,
        )

        if self._has_shutdown_strategy(app, ShutdownHookFailureStrategy.DELETE):
            await self._delete_application_async(app)
            logger.info("Deleting application %r.", app.metadata.name)
            return

        # else strategy 'give_up'
        app.status.state = ApplicationState.DEGRADED
        await self.kubernetes_api.update_application_status(
            namespace=app.metadata.namespace,
            name=app.metadata.name,
            body=app,
        )

        logger.debug(
            f"{app.metadata.name} to ApplicationState.DEGRADED because of previous"
            f"state ApplicationState.WAITING_FOR_CLEANING"
        )

    async def _shutdown_acknowledged_async(self, app: Application) -> bool:
        """Report whether the application has acknowledged the shutdown request.

        A missing application means the deletion finished. A stored
        application without a deletion timestamp succeeds when its state
        has left WAITING_FOR_CLEANING.

        Args:
            app (Application): application whose shutdown is being checked.

        Returns:
            bool: True if the shutdown was acknowledged, False otherwise.
        """
        try:
            stored = await self.kubernetes_api.read_application_async(
                namespace=app.metadata.namespace,
                name=app.metadata.name,
            )
        except ClientResponseError as e:
            if e.status == 404:
                return True
            raise

        return (
            stored.metadata.deleted is None
            and stored.status.state is not ApplicationState.WAITING_FOR_CLEANING
        )

    async def _check_shutdown_success_async(self, app: Application) -> bool:
        """Poll for the shutdown acknowledgement until the grace period ends.

        The grace period is the maximum wait. The check returns as soon as
        the application acknowledges the shutdown. A transient API error
        counts as a missing acknowledgement and is checked again.

        Args:
            app (Application): application whose shutdown is being checked.

        Returns:
            bool: True if the shutdown completed, False otherwise.
        """
        timeout = (
            app.spec.shutdown_grace_time
            if app.spec.shutdown_grace_time is not None
            else self.hooks.shutdown.timeout
        )
        elapsed = 0
        while True:
            try:
                if await self._shutdown_acknowledged_async(app):
                    return True
            except ClientError as err:
                if not is_transient_api_error(err):
                    raise
                logger.warning(
                    "Shutdown check of %r failed: %s", app.metadata.name, err
                )
            remaining = timeout - elapsed
            if remaining <= 0:
                return False
            delay = min(SHUTDOWN_POLL_INTERVAL, remaining)
            await asyncio.sleep(delay)
            elapsed += delay

    def _has_shutdown_strategy(
        self, app: Application, strategy: ShutdownHookFailureStrategy
    ) -> bool:
        """Checks wether the given strategy is configured to be used by the app. If no
        strategy is configured within the app, the global configuration is used

        Args:
            app (Application): application to shutdown
            strategy (ShutdownHookFailureStrategy): shutdown failure strategy to check

        Returns:
            bool: True if strategy is being used as failure strategy
        """
        if app.spec.shutdown_failure_strategy is not None:
            return app.spec.shutdown_failure_strategy == strategy.value

        return self.hooks.shutdown.failure_strategy == strategy.value

    # endregion

    async def _reconcile_application(self, app):
        if not app.status.scheduled_to:
            raise InvalidStateError(
                "Application is scheduled but no cluster is assigned"
            )

        # Mangle desired spec resource by Mangling hook
        await self.kubernetes_api.read_cluster(
            namespace=app.status.scheduled_to.namespace,
            name=app.status.scheduled_to.name,
        )

        # Translate TOSCA or CSAR to k8s manifest
        await listen.hook(
            HookType.ApplicationToscaTranslation,
            controller=self,
            app=app,
        )

        generate_default_observer_schema(app)
        update_last_applied_manifest_from_spec(app)
        await listen.hook(
            HookType.ApplicationMangling,
            app=app,
            api_endpoint=self.api_endpoint,
            ssl_context=self.ssl_context,
            config=self.hooks,
            client_ca=self.client_ca,
        )

        if not app.status.last_observed_manifest:
            # Initial creation of the application: create all resources
            delta = ResourceDelta(
                new=tuple(app.status.last_applied_manifest), modified=(), deleted=()
            )
        else:
            delta = ResourceDelta.calculate(app)

        if not delta:
            logger.info(f"{app.metadata.name} is up-to-date")
            return

        # Ensure finalizer exists before changing Kubernetes objects
        await self._ensure_finalizer(app)

        if not app.status.running_on:
            # Transition into "CREATING" state if the application is currently
            # not running on any cluster.
            logger.debug(
                f"{app.metadata.name} transition to ApplicationState.CREATING "
                f"as it is currently not running on any cluster"
            )
            app.status.state = ApplicationState.CREATING
        else:
            # Transition into "RECONCILING" state if application is already
            # running.
            logger.debug(
                f"{app.metadata.name} transition to "
                f"ApplicationState.RECONCILING as application is "
                f"already running"
            )
            app.status.state = ApplicationState.RECONCILING

        await self.kubernetes_api.update_application_status(
            namespace=app.metadata.namespace, name=app.metadata.name, body=app
        )

        await self._apply_manifest(app, delta)

        # Transition into "RUNNING" state
        logger.debug(f"{app.metadata.name} transition to ApplicationState.RUNNING")
        app.status.state = ApplicationState.RUNNING
        app.status.reason = None
        await self.kubernetes_api.update_application_status(
            namespace=app.metadata.namespace, name=app.metadata.name, body=app
        )

    async def _apply_manifest(self, app, delta):
        # Append "kubernetes_resources_deletion" finalizer if not already present.
        # This will prevent the API from deleting the resource without removing the
        # Kubernetes resources.
        if "kubernetes_resources_deletion" not in app.metadata.finalizers:
            app.metadata.finalizers.append("kubernetes_resources_deletion")
            await self.kubernetes_api.update_application(
                namespace=app.metadata.namespace, name=app.metadata.name, body=app
            )

        cluster = await self.kubernetes_api.read_cluster(
            namespace=app.status.scheduled_to.namespace,
            name=app.status.scheduled_to.name,
        )

        async with KubernetesClient.for_cluster(cluster) as kube:
            # Delete all resources that are no longer in the spec
            for deleted in delta.deleted:
                await listen.hook(
                    HookType.ResourcePreDelete,
                    app=app,
                    cluster=cluster,
                    resource=deleted,
                    controller=self,
                )
                resp = await kube.delete_async(deleted)
                await listen.hook(
                    HookType.ResourcePostDelete,
                    app=app,
                    cluster=cluster,
                    resource=deleted,
                    response=resp,
                )

            # Create new resource
            for new in delta.new:
                await listen.hook(
                    HookType.ResourcePreCreate,
                    app=app,
                    cluster=cluster,
                    resource=new,
                    controller=self,
                )
                resp = await kube.apply(new)
                await listen.hook(
                    HookType.ResourcePostCreate,
                    app=app,
                    cluster=cluster,
                    resource=new,
                    response=resp,
                )

            # Update modified resource
            for modified in delta.modified:
                await listen.hook(
                    HookType.ResourcePreUpdate,
                    app=app,
                    cluster=cluster,
                    resource=modified,
                    controller=self,
                )
                resp = await kube.apply(modified)
                await listen.hook(
                    HookType.ResourcePostUpdate,
                    app=app,
                    cluster=cluster,
                    resource=modified,
                    response=resp,
                )

        # Application is now running on the scheduled cluster
        app.status.running_on = app.status.scheduled_to

    @staticmethod
    def _as_bytes(chunk):
        """Normalize exec stream chunks to bytes."""
        if chunk is None:
            return b""
        if isinstance(chunk, bytes):
            return chunk
        return chunk.encode()

    @classmethod
    def _read_exec_output(cls, client):
        """Drain stdout and stderr from a non-interactive pod exec stream."""
        stdout = bytearray()
        stderr = bytearray()
        while client.is_open():
            client.update(timeout=1)
            if client.peek_stdout():
                stdout.extend(cls._as_bytes(client.read_stdout()))
            if client.peek_stderr():
                stderr.extend(cls._as_bytes(client.read_stderr()))
        if client.peek_stdout():
            stdout.extend(cls._as_bytes(client.read_stdout()))
        if client.peek_stderr():
            stderr.extend(cls._as_bytes(client.read_stderr()))
        return bytes(stdout), bytes(stderr), client.returncode

    def _pod_exec(self, core_v1, app_name, app_namespace, command, stdin_bytes=None):
        """Run a command in a pod and return its stdout.

        If ``stdin_bytes`` is given, the payload is written to the command.
        """
        try:
            client = stream(
                core_v1.connect_get_namespaced_pod_exec,
                app_name,
                app_namespace,
                command=command,
                stderr=True,
                stdin=stdin_bytes is not None,
                stdout=True,
                tty=False,
                binary=True,
                _preload_content=False,
            )
        except Exception as exc:
            cause = exc.__cause__ or exc.__context__
            detail = f"{type(exc).__name__}: {exc}"
            if cause is not None:
                detail = (
                    f"{detail}; cause={type(cause).__name__}: {cause}"
                    f" status={getattr(cause, 'status', None)}"
                    f" reason={getattr(cause, 'reason', None)}"
                )
            raise MigrationError(
                f"Exec {command!r} failed in pod {app_name}: {detail}"
            ) from exc
        try:
            if stdin_bytes is not None:
                client.write_stdin(stdin_bytes)

            stdout, stderr, returncode = self._read_exec_output(client)
            if returncode != 0:
                raise MigrationError(
                    f"Command {command!r} failed in pod {app_name}: "
                    f"{stderr.decode(errors='replace')}"
                )
            return stdout
        except MigrationError:
            raise
        except Exception as exc:
            raise MigrationError(
                f"Command {command!r} failed in pod {app_name}: {exc}"
            ) from exc
        finally:
            client.close()

    def _write_pod_file(self, core_v1, app_name, app_namespace, path, payload):
        """Write bytes to a file in a pod.

        The payload is sent as base64 command arguments and decoded in the pod.
        Empty payloads create an empty file.
        """
        if not payload:
            self._pod_exec(
                core_v1,
                app_name,
                app_namespace,
                ["sh", "-c", 'cat /dev/null > "$1"', "--", path],
            )
            return

        chunk_size = 24 * 1024
        for index, offset in enumerate(range(0, len(payload), chunk_size)):
            chunk = base64.b64encode(payload[offset : offset + chunk_size]).decode()
            redirect = ">" if index == 0 else ">>"
            self._pod_exec(
                core_v1,
                app_name,
                app_namespace,
                [
                    "sh",
                    "-c",
                    f'printf %s "$1" | base64 -d {redirect} "$2"',
                    "--",
                    chunk,
                    path,
                ],
            )

    async def transfer_file(self, src_cnf, trg_cnf, app_name, app_namespace, file):

        tries = 0
        while True:
            logger.info("Trying migration of %s" % file)

            try:
                config.load_kube_config(src_cnf)
                core_v1_src = core_v1_api.CoreV1Api()
                sha_src = self._pod_exec(
                    core_v1_src, app_name, app_namespace, ["sha256sum", file]
                )
                payload = self._pod_exec(
                    core_v1_src, app_name, app_namespace, ["cat", file]
                )

                config.load_kube_config(trg_cnf)
                core_v1_trg = core_v1_api.CoreV1Api()
                self._write_pod_file(
                    core_v1_trg, app_name, app_namespace, file, payload
                )
                sha_trg = self._pod_exec(
                    core_v1_trg, app_name, app_namespace, ["sha256sum", file]
                )
            except Exception as exc:
                logger.warning("Migration of %s failed: %s", file, exc)
                tries += 1
                if tries >= self.migration_max_retries:
                    raise MigrationError("") from exc
                await asyncio.sleep(1)
                continue

            if sha_trg == sha_src:
                logger.debug("Migration of %s finished successfully" % file)
                break

            logger.warning(
                "Migration of %s failed: src=%r trg=%r", file, sha_src, sha_trg
            )
            tries += 1
            if tries >= self.migration_max_retries:
                raise MaxTriesError("")
            await asyncio.sleep(1)

    async def _wait_for_pod_ready(self, core_v1, name, namespace, timeout=120):
        """Wait until the named pod reports the Ready condition."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                resp = core_v1.read_namespaced_pod(
                    name=name,
                    namespace=namespace,
                    _request_timeout=5,
                )
            except Exception:
                await asyncio.sleep(1)
                continue
            conditions = resp.status.conditions or []
            if any(
                condition.type == "Ready" and condition.status == "True"
                for condition in conditions
            ):
                return
            await asyncio.sleep(1)
        raise MigrationError(
            f"Pod {name} in namespace {namespace} did not become Ready"
        )

    async def transfer_data(self, src_cluster, trg_cluster, app):

        src_cluster = await self.kubernetes_api.read_cluster(
            namespace=src_cluster.namespace, name=src_cluster.name
        )
        trg_cluster = await self.kubernetes_api.read_cluster(
            namespace=trg_cluster.namespace, name=trg_cluster.name
        )

        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8"
        ) as src, tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as trg:
            src.write(json.dumps(src_cluster.spec.kubeconfig))
            src.flush()
            trg.write(json.dumps(trg_cluster.spec.kubeconfig))
            trg.flush()

            for manifest in app.spec.manifest:
                if manifest["kind"] == "Pod":
                    namespace = getattr(manifest["metadata"], "namespace", "default")
                    writable = self._writable_volume_names(manifest)
                    for container in manifest["spec"]["containers"]:
                        mounts = [
                            mount
                            for mount in container.get("volumeMounts", []) or []
                            if mount.get("name") in writable
                        ]
                        if mounts:

                            config.load_kube_config(src.name)
                            core_v1_src = core_v1_api.CoreV1Api()
                            await self._wait_for_pod_ready(
                                core_v1_src,
                                manifest["metadata"]["name"],
                                namespace,
                            )

                            config.load_kube_config(trg.name)
                            core_v1_trg = core_v1_api.CoreV1Api()
                            await self._wait_for_pod_ready(
                                core_v1_trg,
                                manifest["metadata"]["name"],
                                namespace,
                            )

                            config.load_kube_config(src.name)
                            core_v1_src = core_v1_api.CoreV1Api()

                            for volume_mount in mounts:
                                files = self._pod_exec(
                                    core_v1_src,
                                    manifest["metadata"]["name"],
                                    namespace,
                                    [
                                        "find",
                                        volume_mount["mountPath"],
                                        "-type",
                                        "f",
                                    ],
                                ).decode()

                                files = files.splitlines()
                                for file in files:
                                    if file.endswith("/"):
                                        continue
                                    await self.transfer_file(
                                        src.name,
                                        trg.name,
                                        manifest["metadata"]["name"],
                                        namespace,
                                        file,
                                    )

    async def _migrate_application_with_volumes(self, app):
        app = await self.kubernetes_api.read_application_async(
            namespace=app.metadata.namespace, name=app.metadata.name
        )
        if app.status.scheduled_to == app.status.running_on:
            return

        logger.info(
            "Migrate %r (with volume) from %r to %r",
            app,
            app.status.running_on,
            app.status.scheduled_to,
        )
        # Ensure finalizer exists before changing Kubernetes objects
        await self._ensure_finalizer(app)

        # Transition into "MIGRATING" state
        app.status.state = ApplicationState.MIGRATING

        await self.kubernetes_api.update_application_status(
            namespace=app.metadata.namespace, name=app.metadata.name, body=app
        )

        old_app = deepcopy(app)

        # Mangle desired spec resource by Mangling hook
        await self.kubernetes_api.read_cluster(
            namespace=app.status.scheduled_to.namespace,
            name=app.status.scheduled_to.name,
        )
        generate_default_observer_schema(app)
        update_last_applied_manifest_from_spec(app)
        await listen.hook(
            HookType.ApplicationMangling,
            app=app,
            api_endpoint=self.api_endpoint,
            ssl_context=self.ssl_context,
            config=self.hooks,
            client_ca=self.client_ca,
        )

        # Create complete manifest on the new cluster
        delta = ResourceDelta(
            new=tuple(app.status.last_applied_manifest), modified=(), deleted=()
        )

        await self._apply_manifest(app, delta)

        # Try to the migrate the data to the new cluster
        try:
            await self.transfer_data(
                old_app.status.running_on, app.status.running_on, app
            )
        except (MaxTriesError, MigrationError):
            logger.error("Couldn't migrate %r, resetting to old location", app)

            # Delete all resources currently running on the new cluster
            await self._delete_manifest_async(app)
            app = old_app
            app.status.scheduled_to = app.status.running_on
            app.status.migration_retries += 1
            app.status.migration_timeout = int(time.time()) + (
                self.migration_timeout * app.status.migration_retries
            )
        else:
            # Delete all resources currently running on the old cluster
            await self._delete_manifest_async(old_app)
            app.status.migration_retries = 0
            app.status.migration_timeout = 0

        # Transition into "RUNNING" state
        app.status.shutdown_grace_period = None
        app.status.state = ApplicationState.RUNNING
        await self.kubernetes_api.update_application_status(
            namespace=app.metadata.namespace, name=app.metadata.name, body=app
        )

        logger.info("Migration of %r finished", app)

    async def _migrate_application(self, app):
        logger.info(
            f"{app.metadata.name}: Migrate from {app.status.running_on} to "
            f"{app.status.scheduled_to}"
        )

        # Ensure finalizer exists before changing Kubernetes objects
        await self._ensure_finalizer(app)

        # Transition into "MIGRATING" state
        app.status.state = ApplicationState.MIGRATING

        await self.kubernetes_api.update_application_status(
            namespace=app.metadata.namespace, name=app.metadata.name, body=app
        )

        # Delete all resources currently running on the old cluster
        await self._delete_manifest_async(app)

        # Mangle desired spec resource by Mangling hook
        await self.kubernetes_api.read_cluster(
            namespace=app.status.scheduled_to.namespace,
            name=app.status.scheduled_to.name,
        )
        generate_default_observer_schema(app)
        update_last_applied_manifest_from_spec(app)
        await listen.hook(
            HookType.ApplicationMangling,
            app=app,
            api_endpoint=self.api_endpoint,
            ssl_context=self.ssl_context,
            config=self.hooks,
            client_ca=self.client_ca,
        )
        # Create complete manifest on the new cluster
        delta = ResourceDelta(
            new=tuple(app.status.last_applied_manifest), modified=(), deleted=()
        )
        await self._apply_manifest(app, delta)

        # Transition into "RUNNING" state
        app.status.shutdown_grace_period = None
        app.status.state = ApplicationState.RUNNING
        app.status.reason = None
        await self.kubernetes_api.update_application_status(
            namespace=app.metadata.namespace, name=app.metadata.name, body=app
        )
        # Update owners
        await self.kubernetes_api.update_application(
            namespace=app.metadata.namespace, name=app.metadata.name, body=app
        )

        logger.info("Migration of %r finished", app)

    async def _ensure_finalizer(self, app):
        # Append "kubernetes_resources_deletion" finalizer if not already present.
        # This will prevent the API from deleting the resource without removing the
        # Kubernetes resources.
        if "kubernetes_resources_deletion" not in app.metadata.finalizers:
            app.metadata.finalizers.append("kubernetes_resources_deletion")
            await self.kubernetes_api.update_application(
                namespace=app.metadata.namespace, name=app.metadata.name, body=app
            )
