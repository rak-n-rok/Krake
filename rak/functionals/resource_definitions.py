import itertools
import os
import time
from abc import ABC, abstractmethod
from enum import Enum

import yaml

from functionals.utils import (
    run,
    check_cluster_created_and_up,
    check_app_running_on,
    check_app_created_and_up,
    check_return_code,
    check_resource_deleted,
    allow_404,
    is_resource_already_exists,
    _is_not_found,
    DEFAULT_NAMESPACE,
    DEFAULT_WAIT_DELAY,
    DEFAULT_DELETION_DELAY,
    POLL_INTERVAL,
    TRANSIENT_TIMEOUT,
    logger,
)


class ResourceKind(Enum):
    APPLICATION = "application"
    CLUSTER = "cluster"
    METRIC = "metric"
    GLOBALMETRIC = "globalmetric"
    METRICSPROVIDER = "metricsprovider"
    GLOBALMETRICSPROVIDER = "globalmetricsprovider"

    def is_namespaced(self):
        return self not in [self.GLOBALMETRICSPROVIDER, self.GLOBALMETRIC]


class ResourceDefinition(ABC):
    """Definition of a resource for the test environment :class:`Environment`.

    Describes how to create, update and delete a resource with the krakectl utility.
    Also defines checks to perform to test whether these actions were successful.

    Attributes:
        name (str): name of the resource
        kind (ResourceKind): resource kind
        _mutable_attributes (list[str]): list of the attributes of the
            ResourceDefinition which can be modified by its update_resource() method.
        namespace (str, optional): the namespace of the resource

    Raises:
        ValueError: if kind does not match namespace or if name is missing
    """

    def __init__(self, name, kind, namespace=None):
        if not name:
            raise ValueError("name must be provided")
        if bool(namespace) != kind.is_namespaced():
            raise ValueError(
                f"kind {kind!r} does not support namespace, "
                f"but {namespace!r} was provided"
            )
        self.name = name
        self.namespace = namespace
        self.kind = kind
        self.created = False
        self._mutable_attributes = self._get_mutable_attributes()
        self._update_behavior = {}

    @abstractmethod
    def _get_mutable_attributes(self):
        """
        Retrieve the attributes of this ResourceDefinition which can be changed
        using its update_resource() method.

        Returns:
            list[str]: list of attributes of this ResourceDefinition which can be
                modified by its update_resource() method.
        """
        pass

    @abstractmethod
    def _get_default_values(self):
        """Returns the default values of all mutable attributes for the
        ResourceDefinition after creation.

        If no default value exists for an attribute, its default value is set to None.

        Returns:
            dict[str, object]: a dict with the mutable attributes as keys and their
                default values as values.
        """
        pass

    @abstractmethod
    def _get_actual_mutable_attribute_values(self, resource=None):
        """Retrieve the attributes returned by self._get_mutable_attributes() from the
        actual resource.

        Returns:
            dict[str, object]: dict with the attributes returned by
                self._get_mutable_attributes() as keys and the actual resource's values
                of those attributes as values.
        """
        pass

    def _create_or_adopt(self, command, error_message, ignore_verification):
        """Claim a successful write or verify a conflicting retry against one snapshot."""
        self.created = False
        response = run(command, timeout=TRANSIENT_TIMEOUT)
        if response.returncode == 0:
            # A subsequent verification failure still requires cleanup.
            self.created = True
            self._set_default_values()
            if not ignore_verification:
                self._verify_resource()
            return
        if not response.transient_retries or not is_resource_already_exists(response):
            raise AssertionError(f"{error_message} ({response.summary})")

        existing = self.get_resource()
        # Own the resource after a transient retry so cleanup can remove it.
        self.created = True
        metadata = existing["metadata"]
        if (
            metadata["name"] != self.name
            or metadata.get("namespace") != self.namespace
            or metadata.get("deleted") is not None
            or not self._matches_definition(existing["spec"])
        ):
            raise AssertionError(f"{error_message} Conflicting resource after retry.")
        self._set_default_values()
        self._verify_resource(existing)
        logger.warning("Confirmed %s %s after a transient write failure", self.kind, self.name)

    def _matches_definition(self, spec):
        """Metric definitions are checked through their mutable attributes."""
        return True

    def create_resource(self, ignore_verification=False, wait=False):
        """Create the resource."""
        # Create the actual resource based on the initial values of this
        # ResourceDefinition, since these are the values which should be used
        # for the creation.
        error_message = f"The {self.kind} {self.name} could not be created."
        self._create_or_adopt(self.creation_command(wait), error_message, ignore_verification)

    def _set_default_values(self):
        """Checks which attributes of this resource definition have not yet been set
        and sets them to their default values returned by self._get_default_values().
        Only the attributes returned by self._get_mutable_attributes() are taken into
        account.

        Raises:
            AssertionError: If any of the default values is None.
        """
        default_values = self._get_default_values()
        attrs_needing_defaults = [
            attr for attr in self._mutable_attributes if getattr(self, attr) is None
        ]
        for attr in attrs_needing_defaults:
            msg = f"{self.kind} had default value 'None' for attribute '{attr}'."
            assert default_values[attr] is not None, msg
            setattr(self, attr, default_values[attr])

    @abstractmethod
    def creation_command(self, wait):
        """Get the command for creating the resource.

        Args:
            wait (int): time to wait for the resource creation

        Returns:
            list[str]: the command to create the resource, as a list of its parts.
        """
        pass

    def check_created(self, delay=DEFAULT_WAIT_DELAY, expected_state=None):
        """Run the command for checking if the resource has been created.

        Args:
            delay (int, optional): The number of seconds that should be allowed
                before giving up.
            expected_state (str, optional): The expected state of the to be checked
                resource. Normally converts to an ONLINE or RUNNING state.
        """
        run(
            self.get_command(),
            condition=self.creation_acceptance_criteria(expected_state=expected_state),
            interval=POLL_INTERVAL,
            timeout=delay,
        )

    @abstractmethod
    def creation_acceptance_criteria(self, error_message=None, expected_state=None):
        """Verify that the resource has been properly created.

        Args:
            error_message (str, optional): error message to display in case of failure

        Raises:
            AssertionError: if the resource failed to be created properly
        """
        pass

    def delete_resource(self, wait=False):
        """Delete the resource."""
        # The 404 HTTP code is allowed for the cases where the resource has been deleted
        # during the test. Temporary API failures are retried by ``run``.
        run(
            self.delete_command(wait),
            condition=allow_404,
            timeout=DEFAULT_DELETION_DELAY,
        )

    @abstractmethod
    def delete_command(self, wait):
        """Get the command for deleting the resource.

        Returns:
            list[str]: the command to delete the resource, as a list of its parts.
        """
        pass

    def check_deleted(self, delay=DEFAULT_DELETION_DELAY):
        """Run the command for checking if the resource has been deleted.

        Args:
            delay (int, optional): The number of seconds that should be allowed
                before giving up.
        """
        run(
            self.get_command(),
            condition=self.deletion_acceptance_criteria(),
            interval=POLL_INTERVAL,
            timeout=delay,
        )

    def deletion_acceptance_criteria(self, error_message=None):
        """Verify that the resource has been properly deleted.

        Args:
            error_message (str, optional): error message to display in case of failure

        Raises:
            AssertionError: if the resource failed to be deleted properly
        """
        if not error_message:
            error_message = (
                f"Unable to observe the {self.kind} resource {self.name} being deleted"
            )
        return check_resource_deleted(error_message=error_message)

    def get_resource(self, timeout=TRANSIENT_TIMEOUT):
        """Get the resource by executing the krakectl cli command.

        Returns:
            dict: the resource as a dict built from the output of the
                executed command returned by self.get_command().
        """

        response = run(
            self.get_command(),
            condition=check_return_code(
                f"The {self.kind} {self.name} could not be read."
            ),
            timeout=timeout,
        )
        return response.json

    @abstractmethod
    def get_command(self):
        """Generate a command for getting the resource.

        Returns:
            list[str]: the command to get the resource, as a list of its parts.
        """
        pass

    def update_resource(self, **kwargs):
        """Update the resource with the provided information.

        Args:
            **kwargs: keyword arguments matching the arguments of update_command().

        Raises:
            AssertionError: if some attributes don't match
        """
        attributes = {}
        update_behavior = []

        for attr, attr_val in kwargs.items():
            # we do not allow updating name and kind attributes
            msg = f"Attribute '{attr}' is immutable"
            assert attr != "kind" and attr != "name", msg
            if attr == "update_behavior":
                # check if the update_behavior is allowed for this resource
                if all(val in self._update_behavior for val in attr_val):
                    update_behavior = attr_val
            else:
                # we only allow updating existing attributes
                msg = f"'{attr}' is not an attribute of {self.__class__.__name__}"
                assert hasattr(self, attr), msg
                attributes.update({attr: attr_val})
        assert attributes.keys() <= set(self._mutable_attributes), (
            f"Unknown update parameters: {attributes.keys() - set(self._mutable_attributes)}"
        )
        # update this ResourceDefinition object
        self._update_resource_definition(attributes, update_behavior)

        # update the actual resource
        msg = f"The {self.kind} {self.name} could not be updated."
        run(
            self.update_command(**kwargs),
                                condition=check_return_code(msg)
            )

        # After updating the values of the actual resource we want to verify
        # that its values match this ResourceDefinition.
        self._verify_resource()

    def _update_resource_definition(self, attributes, update_behavior):
        """Update this ResourceDefinition object with the given attribute values

        Args:
            attributes (dict[str, object]): dict with the mutable attributes of this
                ResourceDefinition as keys and their new values as values.
                A value of None signalizes that no update should be performed.
            update_behavior (list[str]): list which specifies the update behavior,
                so that the new values are either appended to the previous values
                or all previous values are removed

        Raises:
            AssertionError: if the update is empty
        """
        assert any(value is not None for value in attributes.values()), "Empty update"
        append_flags = {
            "labels": "--remove-existing-labels",
            "cluster_label_constraints": "--remove-existing-label-constraints",
            "cluster_metric_constraints": "--remove-existing-metric-constraints",
        }
        for attr, attr_val in attributes.items():
            if attr_val is None:
                continue
            if attr in append_flags and append_flags[attr] not in update_behavior:
                current = getattr(self, attr)
                attr_val = current | attr_val if isinstance(current, dict) else current + attr_val
            setattr(self, attr, attr_val)

    def _verify_resource(self, resource=None):
        """Verify that the values of the mutable attributes of this ResourceDefinition
        are equal to the values of the attributes of the actual resource.

        Raises:
            AssertionError: if the values of all mutable attributes of this
                ResourceDefinition are not equal to the corresponding values of
                the actual resource.

        """
        # get the values from this resource definition
        expected = dict.fromkeys(self._mutable_attributes)
        for attr in expected:
            expected[attr] = getattr(self, attr)

        # get the attributes from the actual resource
        observed = self._get_actual_mutable_attribute_values(resource)
        assert expected.keys() == observed.keys(), "Unexpected resource attributes"

        for attr in expected:
            msg = f"Unexpected {attr} for {self.kind} {self.name}"
            assert self.attribute_is_equal(attr, expected[attr], observed[attr]), msg

    def attribute_is_equal(self, attr_name, expected, observed):
        """Check whether the expected is equal to the observed.

        Expected to be overridden by subclasses in case the comparison is not
        straightforward.

        Args:
            attr_name (str): the name of the attribute for which this comparison
                is taking place
            expected (object): the expected attribute value
            observed (object): the observed attribute value

        Returns:
            bool: indicating whether expected == observed, given that they are
                the values of the attr_name attribute of this ResourceDefintion object.
        """
        return expected == observed

    @abstractmethod
    def update_command(self, **kwargs):
        """Get a command for updating the application.

        Args:
            **kwargs: the arguments necessary to update the resource.

        Returns:
            list[str]: the command to update the resource, as a list of its parts.
        """
        pass

    @staticmethod
    def _get_label_options(labels):
        """
        Convenience method for generating label lists for krakectl cli commands.

        Example:
            If provided the argument labels={"label1": "value1", "label2": "value2"},
            this method will return the list
            ["-l", "label1=value1", "-l", "label2=value2"],
            which can be used when constructing a cli command like
            "krakectl kube app create -l label1=value1 -l label2=value2 ..."

        Args:
            labels (dict[str, str]): dict of resource labels and their values

        Returns:
            list[str]:
                ['-l', key_1=value_1, '-l', key_2=value_2, ..., '-l', key_n=value_n]
                for all n key, value pairs in labels.
        """
        labels = [k + "=" + v for k, v in labels.items()] if labels else []
        return ResourceDefinition._get_flag_str_options("-l", labels)

    @staticmethod
    def _get_backoff_options(backoff):
        if backoff is not None:
            return ResourceDefinition._get_flag_str_options("--backoff", str(backoff))
        else:
            return ""

    @staticmethod
    def _get_backoff_delay_options(backoff_delay):
        if backoff_delay is not None:
            return ResourceDefinition._get_flag_str_options(
                "--backoff_delay", str(backoff_delay)
            )
        else:
            return ""

    @staticmethod
    def _get_backoff_limit_options(backoff_limit):
        if backoff_limit is not None:
            return ResourceDefinition._get_flag_str_options(
                "--backoff_limit", str(backoff_limit)
            )
        else:
            return ""

    @staticmethod
    def _get_auto_cluster_create_options(auto_cluster_create):
        return ["--auto-cluster-create"] if auto_cluster_create else []

    @staticmethod
    def _get_namespace_options(namespace):
        return ResourceDefinition._get_flag_str_options("--namespace", namespace)

    @staticmethod
    def _get_flag_str_options(flag, values):
        """
        Convenience method for generating option lists for cli commands.

        Example:
            If provided the arguments flag="-L" and
            values=["location is not DE", "foo=bar"], this method will return
            the list ["-L", "location is not DE", "-L", "foo=bar"],
            which can be used when constructing a cli command like
            "krakectl kube app create -L 'location is not DE' -L foo=bar ..."

        Args:
            flag (str): The cli argument flag. The same flag is used for all values.
            values (list[str]): The values of the cli arguments

        Returns:
            list[str]: [flag, val1, flag, val_2, ..., flag, val_n]
                for all n values in values.
        """
        if not values:
            return []
        if isinstance(values, str):
            return [flag, values]
        return list(itertools.chain(*[[flag, val] for val in values]))

    def get_labels(self):
        """Retrieve the labels from the actual resource.

        Returns:
            dict[str, str]: the labels of the resource
        """
        resource = self.get_resource()
        return resource["metadata"]["labels"]


class ApplicationDefinition(ResourceDefinition):
    """Definition of an Application resource for the test environment
    :class:`Environment`.

    Args:
        name (str): name of the application
        manifest_path (str, optional): path to the manifest file to use for the
            creation.
        tosca (Union[PathLike, str], optional): path to the TOSCA file or URL that
            should be used to create the application.
        csar (str, optional): URL to the CSAR file that should be used to
            create the Application.
        constraints (list[str], optional): list of cluster label constraints
            to use for the creation of the application.
        metric_constraints (list[str], optional): cluster metric constraints.
        labels (dict[str, str]): dict of application labels and their values
        hooks (list[str]): list of hooks name to apply to the application.
        migration (bool, optional): migration flag indicating whether the
            application should be able to migrate.
        observer_schema_path (str, optional): path to the observer_schema file to use.
        namespace (str): namespace of the application
    """

    def __init__(
        self,
        name,
        manifest_path=None,
        tosca=None,
        csar=None,
        constraints=None,
        labels=None,
        hooks=None,
        migration=None,
        observer_schema_path=None,
        namespace=DEFAULT_NAMESPACE,
        backoff=None,
        backoff_delay=None,
        backoff_limit=None,
        auto_cluster_create=False,
        metric_constraints=None,
    ):
        super().__init__(name=name, kind=ResourceKind.APPLICATION, namespace=namespace)
        assert (
            manifest_path or tosca or csar
        ), "Resource should be described by Kubernetes manifest, TOSCA or CSAR"
        if manifest_path:
            assert os.path.isfile(manifest_path), f"{manifest_path} is not a file."

        self.manifest_path = manifest_path
        self.tosca = tosca
        self.csar = csar
        self.cluster_label_constraints = constraints or []
        self.cluster_metric_constraints = metric_constraints or []
        self.labels = labels or {}
        self.hooks = hooks or []
        self.migration = migration
        self.observer_schema_path = observer_schema_path
        self.backoff = backoff
        self.backoff_delay = backoff_delay
        self.backoff_limit = backoff_limit
        self.auto_cluster_create = auto_cluster_create
        self._update_behavior = {
            "--remove-existing-labels",
            "--remove-existing-label-constraints",
            "--remove-existing-resource-constraints",
            "--remove-existing-metric-constraints",
            }

    def _get_mutable_attributes(self):
        return [
            "cluster_label_constraints", "cluster_metric_constraints",
            "labels", "migration", "auto_cluster_create",
            "backoff", "backoff_delay", "backoff_limit"
        ]

    def _get_default_values(self):
        defaults = dict.fromkeys(self._mutable_attributes)
        defaults.update({"cluster_label_constraints": []})
        defaults.update({"cluster_metric_constraints": []})
        defaults.update({"labels": {}})
        defaults.update({"migration": True})
        defaults.update({"backoff": 1})
        defaults.update({"backoff_delay": 1})
        defaults.update({"backoff_limit": -1})
        defaults.update({"auto_cluster_create": False})
        return defaults

    def _matches_definition(self, spec):
        if sorted(spec.get("hooks", [])) != sorted(self.hooks):
            return False
        if self.manifest_path:
            with open(self.manifest_path) as manifest:
                return spec["manifest"] == list(yaml.safe_load_all(manifest))
        if self.csar:
            return spec.get("csar") == self.csar
        if self.tosca.startswith("http"):
            return spec.get("tosca") == self.tosca
        with open(self.tosca) as template:
            return spec.get("tosca") == yaml.safe_load(template)

    def _get_actual_mutable_attribute_values(self, resource=None):
        app = self.get_resource() if resource is None else resource
        return {
            "cluster_metric_constraints": app["spec"]["constraints"]["cluster"]["metrics"],
            "cluster_label_constraints": app["spec"]["constraints"]["cluster"][
                "labels"
            ],
            "labels": app["metadata"]["labels"],
            "migration": app["spec"]["constraints"]["migration"],
            "backoff": app["spec"]["backoff"],
            "backoff_delay": app["spec"]["backoff_delay"],
            "backoff_limit": app["spec"]["backoff_limit"],
            "auto_cluster_create": app["spec"]["auto_cluster_create"],
        }

    def creation_command(self, wait):
        app_definition = self.manifest_path or self.tosca or self.csar
        is_url = (
            True
            if self.csar or (self.tosca and self.tosca.startswith("http"))
            else False
        )
        if wait:
            cmd = (
                f"krakectl kube app create {'--url' if is_url else '--file'}"
                f" {app_definition} {self.name} --wait"
                f" --namespace {self.namespace}".split()
            )
        else:
            cmd = (
                f"krakectl kube app create {'--url' if is_url else '--file'}"
                f" {app_definition} {self.name}"
                f" --namespace {self.namespace}".split()
            )

        cmd += self._get_cluster_label_constraint_options(
            self.cluster_label_constraints
        )
        cmd += self._get_flag_str_options("-M", self.cluster_metric_constraints)
        cmd += self._get_label_options(self.labels)
        cmd += self._get_hook_params(self.hooks)

        if self.migration is not None:
            cmd += [self._get_migration_flag(self.migration)]
        if self.observer_schema_path:
            cmd += f" -O {self.observer_schema_path}".split()

        cmd += self._get_backoff_options(self.backoff)
        cmd += self._get_backoff_delay_options(self.backoff_delay)
        cmd += self._get_backoff_limit_options(self.backoff_limit)
        cmd += self._get_auto_cluster_create_options(self.auto_cluster_create)

        return cmd

    @staticmethod
    def _get_migration_flag(migration):
        """
        Determines the migration cli option for a 'krakectl kube app create'
        or 'krakectl kube app update' command, based on the value of the flag 'migration'.

        Depending on the value of 'migration', the cli option is determined as such:
            True: "--enable-migration"
            False: "--disable-migration"
            None: ""

        Args:
            migration (bool, optional): Flag indicating the desired migration cli option

        Returns:
            str: The migration cli option.

        Raises:
            RuntimeError: if migration has an invalid state
        """
        if migration is False:
            migration_flag = "--disable-migration"
        elif migration is True:
            migration_flag = "--enable-migration"
        elif migration is None:
            migration_flag = ""
        else:
            raise RuntimeError("migration must be None, False or True.")
        return migration_flag

    @staticmethod
    def _get_hook_params(hooks):
        """
        Determines the hook cli options for a 'krakectl kube app create'
        or 'krakectl kube app update' command, based on the value of the 'hooks' list.

        Args:
            hooks (list): list containing all hooks

        Returns:
            list: list containing all hook parameters for the cli

        """
        hook_params = []
        if "complete" in hooks:
            hook_params.append("--hook-complete")
        if "shutdown" in hooks:
            hook_params.extend(["--hook-shutdown", "60"])

        return hook_params

    def creation_acceptance_criteria(self, error_message=None, expected_state="RUNNING"):
        if expected_state is None:
            expected_state = "RUNNING"
        return check_app_created_and_up(error_message=error_message,
                                        expected_state=expected_state)

    def delete_command(self, wait):
        if wait:
            return (
                f"krakectl kube app delete {self.name}"
                f" --namespace {self.namespace} --wait".split()
            )
        else:
            return (
                f"krakectl kube app delete {self.name}"
                f" --namespace {self.namespace} ".split()
            )

    def delete_command_wait(self):
        return (
            f"krakectl kube app delete {self.name}"
            f" --namespace {self.namespace}  --wait".split()
        )

    def update_command(
        self,
        cluster_label_constraints=None,
        migration=None,
        labels=None,
        observer_schema_path=None,
        update_behavior=None,
        cluster_metric_constraints=None,
    ):
        """Get a command for updating the application.

        Args:
            cluster_label_constraints (list[str], optional): list of cluster label
                constraints to give the application, e.g. ['location=DE']
            migration (bool, optional): Flag indicating which migration flag should
                be given to the update command.
                    True: --enable-migration
                    False: --disable-migration
                    None: (No flag)
            labels (dict[str, str]): dict of labels with which to update the app.
            observer_schema_path (str): path to the observer schema

        Returns:
            list[str]: the command to update the application, as a list of its parts.
        """
        cmd = f"krakectl kube app update {self.name}".split()
        cmd += self._get_cluster_label_constraint_options(cluster_label_constraints)
        cmd += self._get_flag_str_options("-M", cluster_metric_constraints)
        cmd += self._get_label_options(labels)
        if migration is not None:
            cmd += [self._get_migration_flag(migration)]
        if observer_schema_path:
            cmd += f" -O {observer_schema_path}".split()
        if update_behavior:
            cmd += (' '.join(update_behavior)).split()
        return cmd

    def _get_cluster_label_constraint_options(self, cluster_label_constraints):
        """
        Convenience method for generating cluster label constraints lists for
        krakectl cli commands.

        Example:
            If provided the argument labels=["constraint1", "constraint2"},
            this method will return the list ["-L", "constraint1", "-L", "constraint2"],
            which can be used when constructing a cli command like
            "krakectl kube app create -L constraint1 -L constraint2 ..."

        Args:
            cluster_label_constraints (list[str]): list of cluster label constraints
                to give the application, e.g. ['location is DE']

        Returns:
            list[str]: ['-L', constr_1, '-L', constr_2, ..., '-L', constr_n]
                for all n constraints in cluster_label_constraints.

        """
        return self._get_flag_str_options("-L", cluster_label_constraints)

    def check_running_on(
        self, cluster_name, within=60, after_delay=0, error_message=""
    ):
        """Run the command for checking that the application is running on the
        specified cluster.

        The first check occurs after `after_delay` seconds. A zero `within`
        requests a single observation.

        An AssertionError is raised if the application is not running on cluster
        `cluster_name` within `within` seconds of the first check.

        Args:
            cluster_name (str): Name of the cluster on which the application is
                expected to run.
            within (int): number of seconds it is allowed to take until the app
                is running on the cluster `cluster_name`.
            after_delay (int): number of seconds to delay before checking.
            error_message (str): displayed error message in case of error.
        """
        if not error_message:
            error_message = (
                f"Unable to observe that the application {self.name} "
                f"is running on cluster {cluster_name}."
            )
        if after_delay:
            time.sleep(after_delay)
        return run(
            self.get_command(),
            timeout=within,
            interval=POLL_INTERVAL,
            condition=check_app_running_on(cluster_name, error_message),
        ).json

    def get_command(self):
        return f"krakectl kube app get {self.name} -o json -n {self.namespace}".split()

    def get_running_on(self, strict=False):
        """Run the command for getting the application and return the name of
        the cluster it is running on.

        Args:
            strict (bool): Flag signaling whether to be strict and only return
            running_on if it is equal to scheduled_to.

        Returns:
            str: the name of the cluster the application is running on or None
            if scheduled_to != running_on
        """
        app_dict = self.get_resource()
        running_on = app_dict["status"]["running_on"]["name"]
        if strict:
            scheduled_to = app_dict["status"]["scheduled_to"]["name"]
            if scheduled_to != running_on:
                # We cannot be sure where it is running right now...
                return None
        return running_on

    def get_scheduled_to(self):
        """Run the command for getting the application and return the name of
        the cluster it is scheduled to.

        Returns:
            str: the name of the cluster the application is scheduled to
        """
        app_dict = self.get_resource()
        return app_dict["status"]["scheduled_to"]["name"]

    def get_state(self):
        """Run the command for getting the application and return its state.

        Returns:
            str: the current state of the application
        """
        app_dict = self.get_resource()
        return app_dict["status"]["state"]


class ClusterDefinition(ResourceDefinition):
    """Definition of a cluster resource for the test environment :class:`Environment`.

    ``shared_instances`` holds the clusters registered once for the current
    test module.

    Attributes:
        name (str): name of the cluster
        kubeconfig_path (str, optional): path to the kubeconfig file to use
            for the registration.
        labels (dict[str, str], optional): dict of cluster labels and their values
            to use for the creation.
        metrics (list[WeightedMetrics], optional): list of weighted metrics.
        namespace (str): namespace of the cluster
        register (bool, optional): True if the custer should be registered.
            Defaults to False.
    """

    shared_instances = {}

    def __init__(
        self,
        name,
        kubeconfig_path=None,
        labels=None,
        metrics=None,
        namespace=DEFAULT_NAMESPACE,
        backoff=None,
        backoff_delay=None,
        backoff_limit=None,
        register=False,
    ):
        super().__init__(name=name, kind=ResourceKind.CLUSTER, namespace=namespace)
        if register:
            assert os.path.isfile(kubeconfig_path), f"{kubeconfig_path} is not a file."
        self.kubeconfig_path = kubeconfig_path
        self.labels = labels or {}
        if not metrics:
            metrics = []
        self._set_metrics(metrics)
        self.backoff = backoff
        self.backoff_delay = backoff_delay
        self.backoff_limit = backoff_limit
        self.register = register
        self.shared = False
        self._update_behavior = {
            "--remove-existing-labels",
            "--remove-existing-metrics",
            "--remove-existing-cloud-label-constraints",
            "--remove-existing-cloud-metric-constraints",
            }

    def _set_metrics(self, metrics):
        """Change the metric weights this cluster resource definition has
        without updating the actual database resource associated with it.

        Args:
            metrics (list[WeightedMetric]: the new metrics of the cluster
        """
        self._validate_metrics(metrics)
        self.metrics = metrics

    def _validate_metrics(self, metrics):
        """Validate the metrics list based on their weighting.

        Args:
            metrics (list(WeightedMetric)): metrics to validate

        Raises:
            ValueError: if the metrics are a list or the metrics and clusters
                namespace don't match
        """
        if metrics is None:
            raise ValueError("Expected metrics to be a list. Was None.")
        if any(
            [
                weighted_metric.metric.namespace
                and self.namespace != weighted_metric.metric.namespace
                for weighted_metric in metrics
            ]
        ):
            raise ValueError(
                f"Metrics ({metrics}) and cluster's namespace "
                f"{self.namespace} do not match."
            )

    def _get_mutable_attributes(self):
        return ["labels", "metrics"]

    def _get_default_values(self):
        """Returns the default values for all mutable attributes of this resource
        definition.

        Returns:
            dict[str, object]:
                dict with the attributes in self._mutable_attributes as keys and
                their default values as values.
        """
        defaults = dict.fromkeys(self._mutable_attributes)
        defaults.update({"labels": {}})
        defaults.update({"metrics": []})
        defaults.update({"backoff": 1})
        defaults.update({"backoff_delay": 1})
        defaults.update({"backoff_limit": -1})
        return defaults

    def _matches_definition(self, spec):
        """Return whether the stored cluster uses the same API server.

        After a transient registration failure, the retry compares the live
        Cluster with this definition. ``krakectl kube cluster register``
        does not store the kubeconfig file as given: it keeps only the
        current context and replaces certificate file paths with embedded
        certificate data. A byte-for-byte comparison with the original file
        would therefore reject the cluster that this registration created.
        The API server URL stays the same and identifies that cluster.
        Labels and metrics are checked separately as mutable attributes.
        """
        with open(self.kubeconfig_path) as stream:
            config = yaml.safe_load(stream)
        cluster_name = self.name
        current = config.get("current-context")
        if current:
            context = next(
                (
                    item
                    for item in config.get("contexts", [])
                    if item["name"] == current
                ),
                None,
            )
            if context:
                cluster_name = context["context"]["cluster"]
        expected = next(
            item for item in config["clusters"] if item["name"] == cluster_name
        )
        stored = spec.get("kubeconfig", {}).get("clusters") or []
        return (
            len(stored) == 1
            and stored[0].get("cluster", {}).get("server")
            == expected.get("cluster", {}).get("server")
        )

    def _get_actual_mutable_attribute_values(self, resource=None):
        cluster = self.get_resource() if resource is None else resource
        return {
            "labels": cluster["metadata"]["labels"],
            "metrics": cluster["spec"]["metrics"],
        }

    def creation_command(self, wait):
        """TODO: Should be implemented together with
        infrastructure provider implementation.
        """

    def register_resource(self, wait=False, ignore_verification=False):
        """Register the cluster or reuse an already registered matching cluster.

        A newly registered cluster is owned by the caller and deleted later.
        A matching cluster that already exists is adopted for the current test
        and left registered afterwards.
        """
        error_message = f"The {self.kind} {self.name} could not be registered."
        self.created = False
        self.shared = False
        existing = self._read_existing()
        if existing is not None:
            self._adopt_existing(existing, ignore_verification, error_message)
            return

        response = run(self.register_command(wait), timeout=TRANSIENT_TIMEOUT)
        if response.returncode == 0:
            self.created = True
            self._set_default_values()
            if not ignore_verification:
                self._verify_resource()
            return
        if not response.transient_retries or not is_resource_already_exists(response):
            raise AssertionError(f"{error_message} ({response.summary})")

        existing = self._read_existing()
        # Own the resource after a transient retry so cleanup can remove it.
        self.created = True
        if existing is None or not self._can_share(existing):
            raise AssertionError(
                f"{error_message} Conflicting resource after retry."
                if existing is not None
                else f"{error_message} ({response.summary})"
            )
        self._set_default_values()
        if not ignore_verification:
            self._verify_resource(existing)
        logger.warning(
            "Confirmed %s %s after a transient write failure", self.kind, self.name
        )

    def _adopt_existing(self, existing, ignore_verification, error_message):
        """Reuse a stored cluster when its identity matches this definition."""
        if not self._can_share(existing):
            raise AssertionError(
                f"{error_message} Conflicting resource after registration."
            )
        self.shared = True
        self._set_default_values()
        self._apply_shared_registration(existing)
        if not ignore_verification:
            self._verify_resource()

    def _read_existing(self):
        """Return the stored cluster or None when it is absent."""
        response = run(self.get_command(), retry=0, timeout=0)
        if response.returncode == 0:
            return response.json
        if _is_not_found(response):
            return None
        raise AssertionError(
            f"The {self.kind} {self.name} could not be read. ({response.summary})"
        )

    def _can_share(self, existing):
        """Return whether an existing cluster matches this registration."""
        metadata = existing["metadata"]
        return (
            metadata["name"] == self.name
            and metadata.get("namespace") == self.namespace
            and metadata.get("deleted") is None
            and self._matches_definition(existing["spec"])
        )

    def _apply_shared_registration(self, existing):
        """Align kubeconfig, labels and metrics of a reused cluster."""
        self._restore_kubeconfig_if_needed(existing)
        if self._stored_labels_and_metrics_match(existing):
            return
        self._replace_labels_and_metrics(self.labels, self.metrics)

    def _stored_labels_and_metrics_match(self, existing):
        """Return whether the stored labels and metrics already match."""
        labels = existing.get("metadata", {}).get("labels") or {}
        metrics = existing.get("spec", {}).get("metrics") or []
        labels_match = self.attribute_is_equal("labels", self.labels or {}, labels)
        metrics_match = self.attribute_is_equal(
            "metrics", self.metrics or [], metrics
        )
        return labels_match and metrics_match

    def _restore_kubeconfig_if_needed(self, current=None):
        """Write the definition kubeconfig when the stored API server differs."""
        if current is None:
            current = self.get_resource()
        if self._matches_definition(current["spec"]):
            return
        error_message = f"The cluster {self.name} kubeconfig could not be restored."
        run(
            (
                f"krakectl kube cluster update {self.name} -k {self.kubeconfig_path}"
            ).split(),
            condition=check_return_code(error_message),
        )

    def _replace_labels_and_metrics(self, labels, metrics):
        """Replace the stored labels and metrics with the given values."""
        command = f"krakectl kube cluster update {self.name}".split()
        command += ["--remove-existing-labels", "--remove-existing-metrics"]
        command += self._get_label_options(labels or {})
        command += self._get_metrics_options(metrics or [])
        error_message = (
            f"The cluster {self.name} labels or metrics could not be updated."
        )
        run(command, condition=check_return_code(error_message))
        self.labels = labels or {}
        self._set_metrics(metrics or [])

    def reset_shared_state(self):
        """Restore a reused cluster to an unlabeled cluster without metrics.

        A cluster that is already clean stays unchanged. If the reset fails,
        the cluster is registered again. Applications bound to the cluster
        must be gone before the next test starts.
        """
        self._wait_until_no_applications()
        try:
            current = self._read_existing()
            if current is not None and self._is_clean_shared_state(current):
                return
            if current is None:
                raise AssertionError(f"The cluster {self.name} is not registered.")
            self._restore_kubeconfig_if_needed(current)
            labels = current.get("metadata", {}).get("labels") or {}
            metrics = current.get("spec", {}).get("metrics") or []
            if labels or metrics:
                self._replace_labels_and_metrics({}, [])
            state = (current.get("status") or {}).get("state")
            if state != "ONLINE":
                raise AssertionError(
                    f"The cluster {self.name} is {state} after the reset."
                )
            self.check_registered()
        except Exception as err:
            logger.warning("Reset of cluster %s failed: %s", self.name, err)
            self._reregister()
        self._wait_until_no_applications()

    def _is_clean_shared_state(self, current):
        """Return whether the cluster already has the shared baseline state."""
        labels = current.get("metadata", {}).get("labels") or {}
        metrics = current.get("spec", {}).get("metrics") or []
        state = (current.get("status") or {}).get("state")
        return (
            self._matches_definition(current["spec"])
            and not labels
            and not metrics
            and state == "ONLINE"
        )

    def _application_names_on_cluster(self, items):
        """Return names of listed applications that still refer to this cluster."""
        if isinstance(items, dict):
            items = items.get("items", [])
        names = []
        for app in items or []:
            status = app.get("status") or {}
            for key in ("running_on", "scheduled_to"):
                ref = status.get(key) or {}
                if ref.get("name") == self.name:
                    names.append(app["metadata"]["name"])
                    break
        return names

    def _wait_until_no_applications(self):
        """Wait until no application is bound to this cluster."""
        error_message = f"Cluster {self.name} still has applications."

        def no_leftovers(response):
            check_return_code(
                f"The applications on cluster {self.name} could not be listed."
            )(response)
            leftovers = self._application_names_on_cluster(response.json)
            assert not leftovers, (
                f"{error_message} {', '.join(leftovers)}"
            )

        run(
            "krakectl kube app list -a -o json".split(),
            condition=no_leftovers,
            interval=POLL_INTERVAL,
            timeout=DEFAULT_DELETION_DELAY,
        )

    def _reregister(self):
        """Delete and register the cluster again after a failed reset."""
        self.delete_resource()
        self.check_deleted()
        self.shared = False
        self.register_resource()
        self.check_registered()

    def check_registered(self, delay=DEFAULT_WAIT_DELAY, expected_state=None):
        """Run the command for checking if the resource has been registered.

        Args:
            delay (int, optional): The number of seconds that should be allowed
                before giving up.
        """
        run(
            self.get_command(),
            condition=self.creation_acceptance_criteria(expected_state=expected_state),
            interval=POLL_INTERVAL,
            timeout=delay,
        )

    def register_command(self, wait):
        cmd = "krakectl kube cluster register".split()
        cmd += self._get_label_options(self.labels)
        cmd += self._get_metrics_options(self.metrics)
        cmd += self._get_backoff_options(self.backoff)
        cmd += self._get_backoff_delay_options(self.backoff_delay)
        cmd += self._get_backoff_limit_options(self.backoff_limit)
        cmd += ["-k", self.kubeconfig_path]
        return cmd

    def register_acceptance_criteria(self, error_message=None):
        return self.creation_acceptance_criteria(error_message)

    @staticmethod
    def _get_metrics_options(metrics):
        """Convenience method for generating metric lists for krakectl cli commands.

        Example:
            If provided the argument metrics=
            [WeightedMetric("metric_name1", True, 1.0),
            WeightedMetric("metric_name2", False, 2.0)],
            this method will return the list
            ["-m", "metric_name1", "1.0", "-gm", "metric_name2", "2.0"],
            which can be used when constructing a cli command like
            krakectl kube cluster register -m metric_name1 1.0 -gm metric_name2 2.0 ...

        Args:
            metrics (list[WeightedMetric], optional): list of metrics with values.

        Returns:
            list[str]:
                [flag_1, 'key_1', 'value_1', flag_2, 'key_2', 'value_2', ...,
                flag_n, 'key_n', 'value_n'] (where flag_i is either "-m" or "-gm"
                depending on whether the ith item in metrics is namespaced)
                for all n key, value pairs in metrics.
        """
        metrics_options = []
        if metrics is None:
            metrics = []
        for weighted_metric in metrics:
            krakectl_cli_flag = "--global-metric"
            if weighted_metric.metric.kind.is_namespaced():
                krakectl_cli_flag = "--metric"
            metrics_options += [
                krakectl_cli_flag,
                weighted_metric.metric.name,
                str(weighted_metric.weight),
            ]
        return metrics_options

    def creation_acceptance_criteria(self, error_message=None, expected_state="ONLINE"):
        if expected_state is None:
            expected_state = "ONLINE"
        if not error_message:
            error_message = f"The cluster {self.name} was not properly created."
        return check_cluster_created_and_up(error_message=error_message,
                                            expected_state=expected_state)

    def delete_command(self, wait):
        return f"krakectl kube cluster delete {self.name}".split()

    def update_command(self, labels=None, metrics=None, update_behavior=None):
        """Get a command for updating the cluster.

        Args:
            labels (dict[str, str], optional): dict of labels and their values to
                give the cluster, e.g. {'location': 'DE'}
            metrics (list[dict[str, object]], optional): list of dicts with metrics
                and their weights to update the cluster with.
            update_behavior (list[str], optional): list that specifies how the resource
                shall be updated

        Returns:
             list[str]: the command to update the application, as a list of its parts.

        Raises:
            RuntimeError: if the labels or metrics are not present
        """
        if not (labels or metrics):
            msg = (
                "Either labels or metrics must be present in a "
                "cluster update command."
            )
            raise RuntimeError(msg)
        cmd = f"krakectl kube cluster update {self.name}".split()
        cmd += self._get_label_options(labels)
        cmd += self._get_metrics_options(metrics)
        if update_behavior:
            cmd += (' '.join(update_behavior)).split()
        return cmd

    def get_command(self):
        return f"krakectl kube cluster get {self.name} -o json".split()

    def get_state(self):
        """Run the command for getting the cluster and return its state.

        Returns:
            str: the current state of the cluster, serialized as string.

        """
        cluster_dict = self.get_resource()
        return cluster_dict["status"]["state"]

    def get_metrics_reasons(self):
        """Run the command for getting the cluster and return the reasons for the
        metrics failure if there was any.

        Returns:
            dict[str, dict[str, str]]: the serialized reasons for the metrics failure,
                with the name of the metrics as key, and the deserialized reasons as
                values.

        """
        cluster_dict = self.get_resource()
        return cluster_dict["status"]["metrics_reasons"]

    def get_metrics(self):
        """Run the command for getting the cluster and return its metrics.

        Returns:
            list[dict[str, str]]: list of metrics, where each metric is a dict with
                its name under the key 'name', and its value under the key 'weight'.

        """
        cluster_dict = self.get_resource()
        return cluster_dict["spec"]["metrics"]

    def attribute_is_equal(self, attr_name, expected, observed):
        """Overriding attribute_is_equal() of the ResourceDefinition class,
        since the metrics attribute of ClusterDefinition needs to be compared
        differently.

        Args:
            attr_name (str): the name of the attribute for which this comparison
                is taking place
            expected (list[WeightedMetric]): the expected attribute value
            observed (list[dict[str, object]]): the observed attribute value.
                Each metric dictionary has the three keys 'name', 'namespaced'
                and 'weight' as keys and the metric's corresponding values as values.

        Returns:
            bool: indicating whether expected == observed, given that they are
                the values of the attr_name attribute of this ResourceDefintion object.
        """
        if attr_name != "metrics":
            return super().attribute_is_equal(attr_name, expected, observed)

        expected_names = [m.metric.name for m in expected]
        observed_by_name = {
            m["name"]: {"namespaced": m["namespaced"], "weight": m["weight"]}
            for m in observed
        }
        return (
            len(expected) == len(observed)
            and len(expected) == len(observed_by_name)
            and all(name in expected_names for name in observed_by_name)
            and all(
                observed_by_name[m.metric.name]["namespaced"]
                == bool(m.metric.namespace)
                for m in expected
            )
            and all(
                observed_by_name[m.metric.name]["weight"] == m.weight for m in expected
            )
        )
