"""Service catalog: what exists, who owns it and what it depends on.

This is the static knowledge an on-call engineer has about the system (the equivalent of a
Backstage catalog entry), and it is included in health reports so the agent can reason about
the dependency graph.

Two kinds of component:
- services (storefront, orders, payments): HTTP services with health endpoints, request
  metrics, structured logs and a deploy history;
- the orders database (postgres): it has a health check and server metrics (connections, lock
  waits, transaction age), but no logs of its own here and no deploy history. What goes wrong
  in it shows up in orders' logs, which is where an investigator reads its errors.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, get_args

# Services with logs and deploys: what search_logs, get_recent_deploys and rollback_deploy take.
ServiceName = Literal["storefront", "orders", "payments"]
SERVICES: tuple[str, ...] = get_args(ServiceName)

# Everything get_service_health and query_metric can observe.
ComponentName = Literal["storefront", "orders", "payments", "postgres"]
COMPONENTS: tuple[str, ...] = get_args(ComponentName)


@dataclass(frozen=True)
class ServiceInfo:
    name: str
    description: str
    owner: str
    depends_on: tuple[str, ...]
    # HTTP health path for services; None for the database, which is probed over its own
    # protocol instead.
    health_path: str | None


CATALOG: dict[str, ServiceInfo] = {
    "storefront": ServiceInfo(
        name="storefront",
        description="Public checkout API (FastAPI). Calls orders for checkout and order lookups.",
        owner="team-web",
        depends_on=("orders",),
        health_path="/health",
    ),
    "orders": ServiceInfo(
        name="orders",
        description="Order management (Spring Boot). Stores orders in Postgres, charges payments.",
        owner="team-commerce",
        depends_on=("postgres", "payments"),
        health_path="/actuator/health",
    ),
    "payments": ServiceInfo(
        name="payments",
        description="Card charges (FastAPI). No downstream dependencies in this system.",
        owner="team-payments",
        depends_on=(),
        health_path="/health",
    ),
    "postgres": ServiceInfo(
        name="postgres",
        description="The orders database (Postgres 16). Health and server metrics only: its "
        "errors show up in orders' logs, and it has no deploy history.",
        owner="team-data",
        depends_on=(),
        health_path=None,
    ),
}


def dependency_summary() -> str:
    """One line per component, used in the agent's system prompt."""
    lines = []
    for info in CATALOG.values():
        deps = ", ".join(info.depends_on) or "none"
        lines.append(f"- {info.name} (owner {info.owner}): {info.description} Depends on: {deps}.")
    return "\n".join(lines)
