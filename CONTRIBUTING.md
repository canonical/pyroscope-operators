# Contributing

## Overview

This documents explains the processes and practices recommended for contributing enhancements to
this operator.

- Generally, before developing enhancements to this charm, you should consider [opening an issue
  ](https://github.com/canonical/pyroscope-operators/issues) explaining your use case.
- If you would like to chat with us about your use-cases or proposed implementation, you can reach
  us at the [Canonical Observability Matrix public channel](https://matrix.to/#/#cos:ubuntu.com)
  or [Discourse](https://discourse.charmhub.io/).
- Familiarising yourself with the [Charmed Operator Framework](https://juju.is/docs/sdk) library
  will help you a lot when working on new features or bug fixes.
- All enhancements require review before being merged. Code review typically examines
  - code quality
  - test coverage
  - user experience for Juju administrators this charm.
- Please help us out in ensuring easy to review branches by rebasing your pull request branch onto
  the `main` branch. This also avoids merge commits and creates a linear Git commit history.

## Developing

You can use the environments created by `tox` for development:

```shell
tox --notest -e unit
source .tox/unit/bin/activate
```

### Container images

We are using the following images built by [oci-factory](https://github.com/canonical/oci-factory):
- `ubuntu/pyroscope`
  - [source](https://github.com/canonical/pyroscope-rock)
  - [dockerhub](https://hub.docker.com/r/ubuntu/pyroscope)
- `ubuntu/nginx`
  - [source](https://github.com/canonical/nginx-rock)
  - [dockerhub](https://hub.docker.com/r/ubuntu/nginx)
- `nginx/nginx-prometheus-exporter`
  - (upstream image) (WIP: https://github.com/canonical/nginx-prometheus-exporter-rock)
  - [dockerhub](https://hub.docker.com/r/nginx/nginx-prometheus-exporter)

### Testing

```shell
tox -e fmt           # update your code according to formatting rules
tox -e lint          # lint the codebase
tox -e unit          # run the unit testing suite
tox -e integration   # run the integration testing suite
tox                  # runs 'lint' and 'unit' environments
```

Integration tests are specified in Gherkin feature files in [`tests/features`](tests/features), one file per
feature, and run with [pytest-bdd] against a Juju model with [jubilant]. Each feature has a
`tests/integration/test_<feature>.py` module that only loads its scenarios with `scenarios("<feature>.feature")`, so
that every feature runs in a model of its own.

Step definitions live in [`tests/integration/steps`](tests/integration/steps), one module per topic, registered in
`tests/integration/conftest.py`. The charms Pyroscope relates to are listed in `COUNTERPARTS` in `steps/relations.py`,
so that `Pyroscope is related to <name> over "<endpoint>"` works for any of them.

The steps query Pyroscope and the COS charms with [observability-clients].

All the scenarios of a feature share their model, so a scenario's `Given` steps must bring the model to the state
it needs, whatever ran before: deploy or integrate only what is missing, and wait for it to settle. Tag a scenario
with `@skip`, and say why in the feature's description, when no passing test exists for it yet.

[pytest-bdd]: https://pytest-bdd.readthedocs.io/
[jubilant]: https://documentation.ubuntu.com/jubilant/
[observability-clients]: https://pypi.org/project/observability-clients/

## Build charm

Build the charm in this git repository using:

```shell
cd ./worker; charmcraft pack
cd ./coordinator; charmcraft pack
```

This will create:
- `coordinator/pyroscope-coordinator-k8s_ubuntu@26.04-amd64.charm`
- `worker/pyroscope-worker-k8s_ubuntu@26.04-amd64.charm`

### Deploy

```bash
# Create a model
juju add-model dev
# Enable DEBUG logging
juju model-config logging-config="<root>=INFO;unit=DEBUG"
# Deploy the charm
juju deploy ./coordinator/pyroscope-coordinator-k8s_ubuntu@26.04-amd64.charm \
    --resource nginx-image=ghcr.io/canonical/nginx@sha256:6415a2c5f25f1d313c87315a681bdc84be80f3c79c304c6744737f9b34207993  \
    --resource nginx-prometheus-exporter-image=nginx/nginx-prometheus-exporter:1.1.0 \
    --trust pyroscope
juju deploy ./worker/pyroscope-worker-k8s_ubuntu@26.04-amd64.charm \
    --resource pyroscope-image=ubuntu/pyroscope:2.5-26.04_edge \
    --trust pyroscope-worker
juju integrate pyroscope pyroscope-worker
```

You'll also need an s3-compatible backend. The integration tests use the `seaweedfs-k8s` charm related directly to `pyroscope:s3` (see `deploy_swfs` in `tests/integration/helpers.py`), which is the quickest way to get a working backend:

```shell
juju deploy seaweedfs-k8s swfs --channel latest/edge
juju integrate pyroscope:s3 swfs
```

Alternatively, use any s3-compatible backend such as Ceph or Minio behind an [s3-integrator charm](https://charmhub.io/s3-integrator); see [this doc](https://discourse.charmhub.io/t/cos-lite-docs-set-up-minio-for-s3-testing/15211) for that route.