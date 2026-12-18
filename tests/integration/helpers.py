# Copyright 2025 Canonical Ltd.
# See LICENSE file for licensing details.
import json
import logging
import os
import shlex
import subprocess
from pathlib import Path
from typing import Literal, Optional, Sequence

import jubilant
import yaml
from jubilant import Juju
from lightkube import Client
from lightkube.resources.core_v1 import Pod
from observability_clients import Pyroscope
from pytest_jubilant import get_resources, pack

REPO_ROOT = Path(__file__).resolve().parents[2]

CI_TRUE_VALUES = {"1", "true", "yes"}
COORDINATOR_CHARM_FILENAME = "pyroscope-coordinator-k8s_ubuntu@26.04-amd64.charm"
WORKER_CHARM_FILENAME = "pyroscope-worker-k8s_ubuntu@26.04-amd64.charm"

# Application names used uniformly across the tests
SWFS_APP = "swfs"
WORKER_APP = "pyroscope-worker"
PYROSCOPE_APP = "pyroscope"
TRAEFIK_APP = "trfk"
OTEL_COLLECTOR_APP = "opentelemetry-collector"
SSC_APP = "ssc"
CATALOGUE_APP = "catalogue"
GRAFANA_APP = "grafana"

# Ports of the charms, hardcoded here instead of imported from the charm sources to
# avoid dependency and PYTHONPATH conflicts: the coordinator's nginx serves the HTTP
# and gRPC endpoints (coordinator/src/nginx_config.py), and every worker serves its
# HTTP API, with the /ready endpoint, on its own port (worker/src/pyroscope.py).
NGINX_HTTP_PORT = 8080
NGINX_GRPC_PORT = 42424
WORKER_HTTP_PORT = 4040
# the nginx-prometheus-exporter sidecar of the coordinator
NGINX_EXPORTER_PORT = 9113

# we don't import this from the coordinator module because that'd mean we need to
# bring in the whole charm's dependencies just to run the integration tests
ALL_ROLES = [
    "query-frontend",
    "query-backend",
    "distributor",
    "segment-writer",
    "metastore",
    "compaction-worker",
    "tenant-settings",
    "ad-hoc-profiles",
]
ALL_WORKERS = [f"{WORKER_APP}-" + role for role in ALL_ROLES]
CHANNELS = {
    "grafana-k8s": "12.4/stable",
    "catalogue-k8s": "3.0/stable",
    "opentelemetry-collector-k8s": "0.130/stable",
}
PROFILEGEN_SCRIPT_PATH = REPO_ROOT / "scripts" / "profilegen.py"

logger = logging.getLogger(__name__)


def deploy_swfs(juju: Juju, swfs_app: str = SWFS_APP):
    """Deploy SeaweedFS as an S3 test backend."""
    if swfs_app not in juju.status().apps:
        juju.deploy("seaweedfs-k8s", app=swfs_app, channel="latest/edge")
    juju.wait(
        lambda status: jubilant.all_active(status, swfs_app),
        error=jubilant.any_error,
        delay=5,
        successes=3,
        timeout=2000,
    )


def _ci_enabled() -> bool:
    return os.getenv("CI", "").strip().lower() in CI_TRUE_VALUES


def _set_ci_charm_paths_if_unset() -> None:
    if not _ci_enabled():
        return

    coordinator_path = Path.cwd() / COORDINATOR_CHARM_FILENAME
    worker_path = Path.cwd() / WORKER_CHARM_FILENAME

    if coordinator_path.is_file() and not os.getenv("COORDINATOR_CHARM_PATH"):
        os.environ["COORDINATOR_CHARM_PATH"] = str(coordinator_path)
    if worker_path.is_file() and not os.getenv("WORKER_CHARM_PATH"):
        os.environ["WORKER_CHARM_PATH"] = str(worker_path)


def get_unit_ip_address(juju: Juju, app_name: str, unit_no: int):
    """Return a juju unit's IP address."""
    return juju.status().apps[app_name].units[f"{app_name}/{unit_no}"].address


def related_apps(juju: Juju, app_name: str, endpoint: str) -> list[str]:
    """Return the apps `app_name` is integrated with over `endpoint`."""
    relations = juju.status().apps[app_name].relations.get(endpoint, [])
    return [relation.related_app for relation in relations]


def coordinator_client(juju: Juju, address: str) -> Pyroscope:
    """A client for the coordinator's nginx on `address`, over TLS when Pyroscope has a CA.

    The client doesn't verify certificates, so the CA isn't needed to query.
    """
    scheme = "https" if related_apps(juju, PYROSCOPE_APP, "certificates") else "http"
    return Pyroscope(url=f"{scheme}://{address}:{NGINX_HTTP_PORT}")


def worker_client(address: str) -> Pyroscope:
    """A client for the HTTP API of a worker on `address`."""
    return Pyroscope(url=f"http://{address}:{WORKER_HTTP_PORT}")


def charm_and_channel_and_resources(
    role: Literal["coordinator", "worker"], charm_path_key: str, charm_channel_key: str
):
    """Pyroscope coordinator or worker charm used for integration testing.

    Build once per session and reuse it in all integration tests to save some minutes/hours.
    """
    _set_ci_charm_paths_if_unset()
    # deploy charm from charmhub
    if channel_from_env := os.getenv(charm_channel_key):
        charm = f"pyroscope-{role}-k8s"
        logger.info("Using published %s charm from %s", charm, channel_from_env)
        return charm, channel_from_env, None
    # else deploy from a charm packed locally
    if path_from_env := os.getenv(charm_path_key):
        charm_path = Path(path_from_env).absolute()
        logger.info("Using local %s charm: %s", role, charm_path)
        # Ensure we read resources from the charm source directory for the
        # requested role, rather than from the parent of a packed charm file
        # which may be the repository root and contain a different charm's
        # metadata.
        return (
            charm_path,
            None,
            get_resources(REPO_ROOT / role),
        )
    # else try to pack the charm
    for _ in range(3):
        logger.info("packing Pyroscope %s charm...", role)
        try:
            pth = pack(REPO_ROOT / role)
        except subprocess.CalledProcessError:
            logger.warning("Failed to build Pyroscope %s. Trying again!", role)
            continue
        pth = _resolve_packed_charm(pth, REPO_ROOT / role)
        os.environ[charm_path_key] = str(pth)
        return pth, None, get_resources(REPO_ROOT / role)
    raise subprocess.CalledProcessError(1, f"pack {role}")


def _resolve_packed_charm(packed: Path, project_dir: Path) -> Path:
    # charmcraft 4.4.1 and 4.4.2 ignore the output directory passed to
    # `charmcraft pack` and leave the .charm file inside the project
    # directory instead: https://github.com/canonical/charmcraft/issues/2854
    # Same workaround as Juju's test helpers: https://github.com/juju/juju/pull/23174
    if packed.is_file():
        return packed
    in_project_dir = project_dir / packed.name
    if in_project_dir.is_file():
        return in_project_dir
    raise FileNotFoundError(
        f"packed charm {packed.name} not found in {packed.parent} or {project_dir}"
    )


def deploy_distributed_cluster(
    juju: Juju,
    roles: Sequence[str],
    coordinator_deployed_as=None,
    wait_for_idle: bool = True,
):
    """Deploy a pyroscope distributed cluster."""
    worker_charm_url, channel, resources = charm_and_channel_and_resources(
        "worker", "WORKER_CHARM_PATH", "WORKER_CHARM_CHANNEL"
    )

    all_workers = []

    for role in roles:
        worker_name = f"{WORKER_APP}-{role}"
        all_workers.append(worker_name)

        juju.deploy(
            worker_charm_url,
            app=worker_name,
            channel=channel,
            trust=True,
            config={"role-all": False, f"role-{role}": True},
            resources=resources,
        )

    return _deploy_cluster(
        juju,
        all_workers,
        coordinator_deployed_as=coordinator_deployed_as,
        wait_for_idle=wait_for_idle,
    )


def deploy_monolithic_worker(juju: Juju):
    """Deploy a worker that runs every role."""
    worker_charm_url, channel, resources = charm_and_channel_and_resources(
        "worker", "WORKER_CHARM_PATH", "WORKER_CHARM_CHANNEL"
    )
    juju.deploy(
        worker_charm_url,
        app=WORKER_APP,
        channel=channel,
        trust=True,
        resources=resources,
    )


def deploy_monolithic_cluster(
    juju: Juju, coordinator_deployed_as=None, wait_for_idle: bool = True
):
    """Deploy a pyroscope-monolithic cluster."""
    deploy_monolithic_worker(juju)
    return _deploy_cluster(
        juju,
        [WORKER_APP],
        coordinator_deployed_as=coordinator_deployed_as,
        wait_for_idle=wait_for_idle,
    )


def _deploy_cluster(
    juju: Juju,
    workers: Sequence[str],
    coordinator_deployed_as: str = None,
    wait_for_idle: bool = False,
):
    logger.info("deploying cluster")

    if coordinator_deployed_as:
        coordinator_app = coordinator_deployed_as
    else:
        coordinator_charm_url, channel, resources = charm_and_channel_and_resources(
            "coordinator", "COORDINATOR_CHARM_PATH", "COORDINATOR_CHARM_CHANNEL"
        )
        juju.deploy(
            coordinator_charm_url,
            PYROSCOPE_APP,
            channel=channel,
            resources=resources,
            trust=True,
        )
        coordinator_app = PYROSCOPE_APP

    for worker in workers:
        juju.integrate(
            coordinator_app + ":pyroscope-cluster", worker + ":pyroscope-cluster"
        )

    deploy_swfs(juju)
    juju.integrate(coordinator_app + ":s3", SWFS_APP)

    if wait_for_idle:
        logger.info("waiting for cluster to be active/idle...")
        juju.wait(
            lambda status: jubilant.all_active(
                status, coordinator_app, *workers, SWFS_APP
            ),
            timeout=2000,
            delay=5,
            successes=3,
        )
    return [coordinator_app, *workers, SWFS_APP]


def ensure_monolithic_cluster(juju: Juju):
    """Deploy and integrate what a monolithic cluster is missing, without waiting for it.

    The scenarios of a feature share a model, so a `Given` step brings the model to the
    state it describes, whatever the scenarios before it left behind.
    """
    apps = juju.status().apps
    if PYROSCOPE_APP not in apps:
        deploy_monolithic_cluster(juju, wait_for_idle=False)
    elif WORKER_APP not in apps:
        deploy_monolithic_cluster(
            juju, coordinator_deployed_as=PYROSCOPE_APP, wait_for_idle=False
        )
    elif SWFS_APP not in related_apps(juju, PYROSCOPE_APP, "s3"):
        juju.integrate(f"{PYROSCOPE_APP}:s3", SWFS_APP)


def get_ingress_proxied_hostname(juju: Juju):
    return json.loads(
        juju.run(TRAEFIK_APP + "/0", "show-proxied-endpoints").results[
            "proxied-endpoints"
        ]
    )[TRAEFIK_APP]["url"].split("://")[1]


def emit_profile(
    endpoint: str,
    service_name: str = "profilegen",
    tls: bool = False,
    ca_path: Optional[str] = None,
    server_name: Optional[str] = None,
):
    env = os.environ.copy()

    profilegen_env = {
        "PROFILEGEN_SERVICE": service_name,
        "PROFILEGEN_ENDPOINT": endpoint,
        "PROFILEGEN_INSECURE": str(not tls),
    }
    if ca_path:
        profilegen_env["PROFILEGEN_CA_PATH"] = ca_path
    if server_name:
        profilegen_env["PROFILEGEN_SERVER_NAME"] = server_name

    env.update(profilegen_env)

    cmd = f"python {str(PROFILEGEN_SCRIPT_PATH)}"

    logger.info(f"running profilegen with env: {profilegen_env!r}")
    out = subprocess.run(
        shlex.split(cmd), text=True, capture_output=True, check=True, env=env
    )
    logger.info(f"profilegen completed; stdout={out.stdout!r}")


# Juju runs the charm container as 170 for `charm-user: non-root` and 171 for `sudoer`.
CHARM_USER_IDS = {"non-root": 170, "sudoer": 171}


def expected_security_contexts(charmcraft_yaml: Path) -> dict[str, int]:
    """Map each container name to the UID (== GID) it must run as.

    Workload containers come from `containers.<name>.uid/gid`; the `charm` container
    comes from `charm-user`. A missing `charm-user` raises, so the test fails loudly
    instead of silently accepting root. A workload container that declares no `uid`
    is left out: it runs as root until its image is hardened (see the TODO in the
    charmcraft.yaml that declares it).
    """
    meta = yaml.safe_load(charmcraft_yaml.read_text())
    expected = {"charm": CHARM_USER_IDS[meta["charm-user"]]}
    for name, container in meta.get("containers", {}).items():
        if "uid" not in container and "gid" not in container:
            continue
        assert container["uid"] == container["gid"], f"{name}: uid and gid differ"
        expected[name] = container["uid"]
    return expected


def assert_security_context(
    model: str, app: str, role: Literal["coordinator", "worker"], unit: int = 0
) -> None:
    """Assert runAsUser/runAsGroup of the declared containers of `<app>-<unit>` match charmcraft.yaml."""
    expected = expected_security_contexts(REPO_ROOT / role / "charmcraft.yaml")
    pod = Client().get(Pod, name=f"{app}-{unit}", namespace=model)
    assert pod.spec is not None
    actual = {c.name: c.securityContext for c in pod.spec.containers}
    assert set(expected) <= set(actual), (
        f"containers {sorted(actual)} lack {sorted(expected)}"
    )
    for name, uid in expected.items():
        ctx = actual[name]
        assert ctx is not None, f"{app}/{name}: no securityContext"
        assert (ctx.runAsUser, ctx.runAsGroup) == (uid, uid), (
            f"{app}/{name}: runs as {ctx.runAsUser}:{ctx.runAsGroup}, expected {uid}:{uid}"
        )
