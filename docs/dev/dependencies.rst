Dependency Management
=====================

This page describes how Python dependencies are managed in the Krake
project.

Abstract vs. Concrete Python Requirements
-----------------------------------------

Throughout this document, we distinguish between two types of dependency
specifications:

-  **Abstract requirements** list only direct dependencies with the
   loosest version restriction possible. Transitive dependencies are not
   included (i.e., dependencies of dependencies). They are easy to
   manage manually. However, the decision which packages and versions
   actually get selected is postponed to the time of installation with
   ``pip``.
-  **Concrete requirements** list all dependencies, including transitive
   dependencies, and everything is *pinned* to a specific version. They
   allow us to *reproduce* the same Python environment over and over
   again, which is especially useful in the CI pipelines. Concrete
   dependencies are difficult to maintain manually, therefore we use
   ``pip-compile`` to derive them from abstract requirements.

Dependencies of ``krake``, ``krakectl`` and ``rak`` Packages
------------------------------------------------------------

The following files in the source tree are related to the dependencies
of the ``krake``, ``krakectl`` and ``rak`` packages:

::

   krake/
   ├── constraints.txt
   ├── requirements/
   │   ├── requirements-py315-test.txt
   │   └── requirements-py315.txt
   ├── krake/
   │   └── pyproject.toml
   ├── rak/
   │   └── pyproject.toml
   └── krakectl/
       └── pyproject.toml

Abstract Requirements (``pyproject.toml``)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The abstract dependencies of the ``krake``, ``krakectl`` and ``rak`` packages
are listed, together with optional extras, in their respective
``pyproject.toml`` package metadata. When installed with pip (for
example as in ``pip install -e ./krake``), pip will take care of
resolving the dependencies and chose the latest possible versions.

Constraints (``constraints.txt``)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The constraints file can be used to restrict the version of a transitive
dependency of ``krake`` and ``krakectl`` *without* making it a direct
dependency.

Concrete Requirements (``requirements/*.txt``)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

For reproducible testing and installations of the ``krake`` and ``krakectl``
combination, we have two sets of concrete requirements in the
``requirements/`` directory. Krake supports exactly one Python release
(currently Python 3.15), which is part of the file names:

-  ``requirements/requirements-py315.txt`` without the ``test`` extras
-  ``requirements/requirements-py315-test.txt`` with the ``test`` extras

These can be used to exactly recreate a Python environment in a fresh
virtualenv, for example an environment with the ``test`` extras:

.. code:: shell

   python3.15 -m venv .venv && source .venv/bin/activate
   pip install --upgrade pip setuptools
   pip install --no-deps -r requirements/requirements-py315-test.txt
   pip install --no-deps -e './krake[test]' -e './krakectl[test]'
   pip check

.. note::

    The ``--no-deps`` switch ensures that no additional, unlisted
    dependencies can slip into the environment. Together with the final
    ``pip check`` this tests if the requirements file is complete.


Regenerating Concrete Requirements
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

If you have modified the abstract dependencies in
``krake/pyproject.toml`` or ``krakectl/pyproject.toml``, you should
regenerate the pinned dependencies with pip-compile_ (part of the
``pip-tools`` package). The commands have to be executed with the
supported Python release from the root directory of the repository:

.. code:: shell

   pip install pip-tools
   pip-compile --constraint=constraints.txt --no-strip-extras \
       --output-file=requirements/requirements-py315.txt \
       krake/pyproject.toml krakectl/pyproject.toml
   pip-compile --constraint=constraints.txt --no-strip-extras --extra=test \
       --output-file=requirements/requirements-py315-test.txt \
       krake/pyproject.toml krakectl/pyproject.toml

By default and intentionally, the current pinned versions are not
updated (“bumped”). This can be triggered by passing the additional
``--upgrade`` switch to update all packages, or
``--upgrade-package <name>`` to update a single package.

.. note::

   The concrete requirements depend on the Python release, because the
   available versions and the transitive dependencies of the packages
   differ between releases. If the supported Python release changes, the
   files have to be renamed and regenerated with the new interpreter.


Dependencies for Tools Used in CI
---------------------------------

The following files in the source tree are related to the dependencies
of the Python tools we use for linting, code coverage and documentation
generation in the CI pipelines:

::

   krake/
   ├── docs/
   │   ├── requirements.in
   │   └── requirements.txt
   └── ci/
       ├── requirements_coverage.in
       ├── requirements_coverage.txt
       ├── requirements_lint.in
       └── requirements_lint.txt

The ``requirements*.in`` files contain the abstract requirements. For
each abstract requirement file there is only one concrete requirements
file (``requirements*.txt``). It is generated for the Python release
provided by the image which was configured for the CI job (we use
``python:3.15`` at the time of writing).

If any of the ``requirements*.in`` files were modified, the concrete
requirements can be regenerated with

.. code:: shell

   pip-compile --no-strip-extras --output-file=ci/requirements_lint.txt ci/requirements_lint.in
   pip-compile --no-strip-extras --output-file=ci/requirements_coverage.txt ci/requirements_coverage.in
   pip-compile --no-strip-extras --output-file=docs/requirements.txt docs/requirements.in

To bump the versions, use the additional ``--upgrade`` switch.

Current Limitations
-------------------

The end-to-end (e2e) test pipeline does not yet consistently use
concrete requirements.


.. _pip-compile: https://pip-tools.readthedocs.io/
