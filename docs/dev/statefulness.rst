============
Statefulness
============

Statefulness is a *property* of an application, if it creates, uses, controls and / or manages
some persistent data. We also talk about a *stateful application* in this context.

  .. note::

      This feature is still under development in Krake, so new features could
      be added or removed in the future. Also, some implementation details might
      change.

      Therefore, this page is subject to changes until this note is removed.

Krake enables statefulness with its shutdown hook :ref:`dev/hooks:Shutdown`, a full
explanation for this mechanism can be found in the linked chapter.
This hook enables Krake to safely shutdown an application for migration or complete deletion.
The following picture shows the overall mechanism.

.. figure:: /img/shutdown_hook.png

    Shutdown hook workflow in Krake

It is important to note, that the shutdown hook itself does NOT save the data or even
stops the application. If the hook is active for a specific application, Krake only calls
a *micro-service* through a network call. This service preferably sits in the same
container as the stateful application; its only task is to stop the corresponding application,
if it receives the command, and then report back, if the application really stopped.
You can view this *micro-service* as the extended arm of Krake.
But this service also doesn't ensure that the data of an application is saved before a
shutdown, since it only initiates the graceful shutdown.
The actual application needs to handle its data integrity and storage itself during the
shutdown process.

Direct file transfer
====================

Krake can copy volume data between two clusters when an application is migrated.
The Kubernetes Application Controller looks for writable volumes in the Pod
manifest: ``emptyDir``, ``persistentVolumeClaim`` and ``hostPath``. ConfigMaps,
Secrets and projected volumes are created again from the manifest on the target
cluster.

The controller waits until the source and target Pods are Ready. It then lists
every file on each writable mount and copies the files through the Kubernetes
exec API. The data flows from the source Pod to the controller and from the
controller to the target Pod. After each file, Krake compares the SHA-256
checksums of the source and target copies. A failed copy is retried for a
configurable number of times. If the transfer still fails, the application
stays on the old cluster.

The controller keeps each file in memory while it copies that file. This path
is intended for small volume contents. Large datasets belong on external
storage, as described below.

The following figure demonstrates this principle.

.. figure:: /img/statefulness_direct.png

    Volume data is copied through the Kubernetes Application Controller

External storage
================

Applications with large or long-lived data can keep that data on external
storage such as an S3-compatible bucket (for example RustFS). The shutdown hook
gives the application a chance to write its state to that storage before the
Pod stops. After the migration, the application on the new cluster reads the
same storage again.

This requires a storage service that both clusters can reach. Krake does not
copy the bucket contents. The storage acts as a shared backend and the
application remains responsible for saving and loading its data.

The following figure demonstrates this principle.

.. figure:: /img/shutdown_hook__external_storage.png

    Shutdown hook workflow with an external persistent storage

This variant requires no mechanism for transferring storage by Krake itself, since the
storage isn't managed by Krake; the storage solution basically acts as a static backend.
