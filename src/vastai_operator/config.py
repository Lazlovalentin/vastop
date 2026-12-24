"""Runtime configuration for the operator."""

from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from .cloudflare.settings import CloudflareSettings
from .release_policy import ReleasePolicy

_IN_CLUSTER_NAMESPACE = Path("/var/run/secrets/kubernetes.io/serviceaccount/namespace")


def _lease_namespace() -> str:
    """Where the leader Lease lives; empty outside a cluster unless set."""
    configured = os.getenv("VAST_LEASE_NAMESPACE", "")
    if configured or not _IN_CLUSTER_NAMESPACE.is_file():
        return configured
    return _IN_CLUSTER_NAMESPACE.read_text().strip()


def _preserve_templates() -> bool:
    mode = os.getenv("VAST_TEMPLATE_MODE", "preserve")
    if mode not in ("preserve", "manage"):
        raise ValueError("VAST_TEMPLATE_MODE must be preserve or manage")
    return mode == "preserve"


def _max_hourly_cost() -> float | None:
    raw = os.getenv("VAST_MAX_HOURLY_COST_USD", "").strip()
    return float(raw) if raw else None


@dataclass(frozen=True)
class OperatorConfig:
    api_group: str = "vast.ai"
    api_version: str = "v1alpha1"
    kind_plural: str = "vastinstances"
    finalizer: str = "vast.ai/instance-finalizer"
    sync_interval_seconds: float = 60.0
    search_timeout_seconds: float = 30.0
    order_refresh_seconds: float = 300.0
    # Worker health probe cadence: 24s = 5 probes per 2 minutes. This is the
    # global floor; spec.healthCheck.intervalSeconds can only slow it down.
    health_probe_seconds: float = 24.0
    # How often a Ready template is read back from Vast.ai to catch drift or
    # an external delete.
    template_verify_seconds: float = 600.0
    # How often credit and spend of the account are read for the metrics.
    account_poll_seconds: float = 300.0
    # How long a create without an answer may still show up on Vast.ai. Must
    # exceed the SDK's 120s request timeout; only then is a launch repeated.
    create_settle_seconds: float = 180.0
    # How long a machine that failed ranks last in its VastOrder; 0 = never.
    failed_machine_seconds: float = 86400.0
    # Leader Lease. An empty namespace turns leader election off.
    lease_namespace: str = ""
    lease_name: str = "vastai-operator"
    lease_duration_seconds: float = 30.0
    lease_renew_deadline_seconds: float = 20.0
    lease_retry_seconds: float = 5.0
    default_api_key_env: str = "VAST_API_KEY"
    # Ceiling on what all rentals of an account cost per hour; None = no limit.
    max_hourly_cost_usd: float | None = None
    # CI owns the templates on Vast.ai: never create, change or delete one,
    # also not for a VastTemplate that is edited, retired or deleted.
    preserve_templates: bool = True
    release_policy: ReleasePolicy = field(default_factory=ReleasePolicy)
    # Worker certificates. Where rentals reach the enrollment service; empty
    # turns enrollment off. The rest is shared by the operator and the service.
    enrollment_url: str = ""
    enrollment_namespace: str = "vast-enrollment"
    enrollment_ttl_seconds: float = 3600.0
    enrollment_trust_domain: str = ""
    enrollment_issuer: str = "gpu-worker"
    # `iss` of the Gateway tickets; empty: the service gives out no ticket keys.
    ticket_issuer: str = ""
    # Public routes of rentals; None turns them off. The operator and the tunnel
    # process share the settings, only the latter has the token.
    cloudflare: CloudflareSettings | None = None
    cloudflare_api_url: str = "https://api.cloudflare.com/client/v4"
    cloudflare_token_env: str = "CLOUDFLARE_API_TOKEN"
    # Where rentals with a public route reach the token broker; empty without one.
    connector_url: str = ""

    def __post_init__(self) -> None:
        """A bad interval, a meaningless limit or a half configured enrollment must not start."""
        if self.account_poll_seconds <= 0:
            raise ValueError("VAST_ACCOUNT_POLL_INTERVAL must be positive")
        limit = self.max_hourly_cost_usd
        if limit is not None and not (math.isfinite(limit) and limit > 0):
            raise ValueError("VAST_MAX_HOURLY_COST_USD must be above 0; empty turns it off")
        for name, url in (
            ("VAST_ENROLLMENT_URL", self.enrollment_url), ("VAST_CONNECTOR_URL", self.connector_url),
        ):
            if url and not re.fullmatch(r"https://[^\s'\"\\]+", url):
                raise ValueError(f"{name} must be an https URL")
        if not 600 <= self.enrollment_ttl_seconds <= 86400:
            raise ValueError("VAST_ENROLLMENT_TTL must be 600 to 86400 seconds")
        roles = sorted(n for n, role in self.release_policy.roles.items() if role.enrollment)
        if roles and not self.enrollment_url:
            raise ValueError(f"roles {', '.join(roles)} need enrollment, but it has no URL")
        for name in self.cloudflare.ports if self.cloudflare else ():
            role = self.release_policy.roles.get(name)
            if role and not role.enrollment:
                raise ValueError(f"role {name} has a public route, so it needs enrollment")

    @classmethod
    def from_env(cls) -> OperatorConfig:
        return cls(
            sync_interval_seconds=float(os.getenv("VAST_SYNC_INTERVAL", "60")),
            search_timeout_seconds=float(os.getenv("VAST_SEARCH_TIMEOUT", "30")),
            order_refresh_seconds=float(os.getenv("VAST_ORDER_REFRESH", "300")),
            health_probe_seconds=float(os.getenv("VAST_HEALTH_PROBE_INTERVAL", "24")),
            template_verify_seconds=float(os.getenv("VAST_TEMPLATE_VERIFY_INTERVAL", "600")),
            account_poll_seconds=float(os.getenv("VAST_ACCOUNT_POLL_INTERVAL", "300")),
            create_settle_seconds=float(os.getenv("VAST_CREATE_SETTLE_SECONDS", "180")),
            failed_machine_seconds=float(os.getenv("VAST_FAILED_MACHINE_SECONDS", "86400")),
            max_hourly_cost_usd=_max_hourly_cost(),
            lease_namespace=_lease_namespace(),
            lease_name=os.getenv("VAST_LEASE_NAME", "vastai-operator"),
            lease_duration_seconds=float(os.getenv("VAST_LEASE_DURATION", "30")),
            lease_renew_deadline_seconds=float(os.getenv("VAST_LEASE_RENEW_DEADLINE", "20")),
            lease_retry_seconds=float(os.getenv("VAST_LEASE_RETRY", "5")),
            preserve_templates=_preserve_templates(),
            release_policy=ReleasePolicy.from_json(os.getenv("VAST_RELEASE_POLICY", "")),
            enrollment_url=os.getenv("VAST_ENROLLMENT_URL", ""),
            enrollment_namespace=os.getenv("VAST_ENROLLMENT_NAMESPACE", "vast-enrollment"),
            enrollment_ttl_seconds=float(os.getenv("VAST_ENROLLMENT_TTL", "3600")),
            enrollment_trust_domain=os.getenv("VAST_ENROLLMENT_TRUST_DOMAIN", ""),
            enrollment_issuer=os.getenv("VAST_ENROLLMENT_ISSUER", "gpu-worker"),
            ticket_issuer=os.getenv("VAST_TICKET_ISSUER", ""),
            cloudflare=CloudflareSettings.from_json(os.getenv("VAST_CLOUDFLARE", "")),
            cloudflare_api_url=os.getenv("VAST_CLOUDFLARE_API_URL", cls.cloudflare_api_url),
            connector_url=os.getenv("VAST_CONNECTOR_URL", ""),
        )


CONFIG = OperatorConfig.from_env()
