# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Steps about Pyroscope's own deployment: deploying, scaling, configuring, health.

Every feature runs in its own model (pytest-jubilant's module-scoped `juju` fixture),
so the scenarios of a feature share it. `Given` steps are idempotent: they bring the
model to the state they describe, whatever an earlier scenario left.
"""

import jubilant
from pytest_bdd import given, parsers, then, when
from tenacity import retry, stop_after_attempt, wait_fixed

from tests.integration.helpers import (
    ALL_ROLES,
    ALL_WORKERS,
    OTEL_COLLECTOR_APP,
    PYROSCOPE_APP,
    SWFS_APP,
    WORKER_APP,
    assert_security_context,
    coordinator_client,
    deploy_distributed_cluster,
    deploy_swfs,
    ensure_monolithic_cluster,
    related_apps,
    worker_client,
)

# The endpoints trail the statuses, so the health check retries until they answer.
_until_answered = retry(stop=stop_after_attempt(10), wait=wait_fixed(10), reraise=True)


def wait_for_active(juju: jubilant.Juju, *apps: str, timeout: float = 2000) -> None:
    juju.wait(
        lambda status: (
            jubilant.all_active(status, *apps)
            and jubilant.all_agents_idle(status, *apps)
        ),
        timeout=timeout,
        delay=10,
        successes=3,
    )


@_until_answered
def assert_endpoints_answer(juju: jubilant.Juju) -> None:
    """Every coordinator unit serves through nginx, and every worker unit is ready."""
    status = juju.status()
    for name, unit in status.apps[PYROSCOPE_APP].units.items():
        assert coordinator_client(juju, unit.address).is_ready("/"), (
            f"{name} doesn't answer through nginx"
        )
    for worker_app in related_apps(juju, PYROSCOPE_APP, "pyroscope-cluster"):
        for name, unit in status.apps[worker_app].units.items():
            assert worker_client(unit.address).is_ready(), f"{name} isn't ready"


def settled_apps(juju: jubilant.Juju) -> list[str]:
    """The applications of the model that become active.

    The OpenTelemetry Collector is blocked without a backend to send to, however well it receives.
    """
    return [app for app in juju.status().apps if app != OTEL_COLLECTOR_APP]


def scale(juju: jubilant.Juju, coordinator_charm, units: int) -> None:
    """Scale the coordinator to `units`, deploying it first if needed.

    A coordinator without an s3 backend and workers is blocked, so this waits for the
    units to exist rather than for them to be active.
    """
    if PYROSCOPE_APP not in juju.status().apps:
        url, channel, resources = coordinator_charm
        juju.deploy(
            url, PYROSCOPE_APP, channel=channel, resources=resources, trust=True
        )
    current = len(juju.status().apps[PYROSCOPE_APP].units)
    if units > current:
        juju.add_unit(PYROSCOPE_APP, num_units=units - current)
    elif units < current:
        juju.remove_unit(PYROSCOPE_APP, num_units=current - units)
    juju.wait(
        lambda status: len(status.apps[PYROSCOPE_APP].units) == units, timeout=1000
    )


@given("Pyroscope is deployed")
def pyroscope_is_deployed(juju: jubilant.Juju):
    ensure_monolithic_cluster(juju)
    wait_for_active(juju, PYROSCOPE_APP, WORKER_APP, SWFS_APP)


@given("Pyroscope is deployed with a worker for every role")
def pyroscope_is_deployed_with_every_role(juju: jubilant.Juju):
    if PYROSCOPE_APP not in juju.status().apps:
        deploy_distributed_cluster(juju, ALL_ROLES, wait_for_idle=False)
    wait_for_active(juju, PYROSCOPE_APP, *ALL_WORKERS, SWFS_APP)


@given("a worker is deployed for every role")
def worker_is_deployed_for_every_role(juju: jubilant.Juju, worker_charm):
    charm_url, channel, resources = worker_charm
    for role in ALL_ROLES:
        if role not in juju.status().apps:
            juju.deploy(
                charm_url,
                role,
                channel=channel,
                resources=resources,
                trust=True,
                config={"role-all": False, f"role-{role}": True},
            )


@when("the coordinator is deployed with an s3 backend and related to the workers")
def coordinator_is_deployed_and_related(juju: jubilant.Juju, coordinator_charm):
    if SWFS_APP not in juju.status().apps:
        deploy_swfs(juju)
    if PYROSCOPE_APP not in juju.status().apps:
        charm_url, channel, resources = coordinator_charm
        juju.deploy(
            charm_url, PYROSCOPE_APP, channel=channel, resources=resources, trust=True
        )
    if SWFS_APP not in related_apps(juju, PYROSCOPE_APP, "s3"):
        juju.integrate(PYROSCOPE_APP + ":s3", SWFS_APP)
    related = related_apps(juju, PYROSCOPE_APP, "pyroscope-cluster")
    for role in ALL_ROLES:
        if role not in related:
            juju.integrate(
                PYROSCOPE_APP + ":pyroscope-cluster", role + ":pyroscope-cluster"
            )


@given(parsers.re(r"the coordinator has (?P<units>\d+) units?"))
def coordinator_has_units(juju: jubilant.Juju, coordinator_charm, units: str):
    scale(juju, coordinator_charm, int(units))


@given(parsers.parse('the "{option}" option is "{value}"'))
def option_is_set(juju: jubilant.Juju, option: str, value: str):
    juju.config(PYROSCOPE_APP, {option: value})
    # juju.config returns before the services restart
    wait_for_active(juju, PYROSCOPE_APP, WORKER_APP)


@then("Pyroscope is healthy")
def pyroscope_is_healthy(juju: jubilant.Juju):
    """Every application is active and idle, and Pyroscope answers on every unit."""
    wait_for_active(juju, *settled_apps(juju))
    assert_endpoints_answer(juju)


@then("every container runs as the user its charmcraft.yaml declares")
def containers_run_as_declared_user(juju: jubilant.Juju):
    assert_security_context(juju.model, PYROSCOPE_APP, "coordinator")
    assert_security_context(juju.model, WORKER_APP, "worker")


@then("the workers are blocked")
def workers_are_blocked(juju: jubilant.Juju):
    # the workers are blocked because of the missing coordinator integration
    juju.wait(lambda status: jubilant.all_blocked(status, *ALL_ROLES), timeout=1000)


@then("the coordinator is blocked")
def coordinator_is_blocked(juju: jubilant.Juju):
    # the coordinator is blocked because of the missing s3 and workers integration
    juju.wait(lambda status: jubilant.all_blocked(status, PYROSCOPE_APP), timeout=1000)
