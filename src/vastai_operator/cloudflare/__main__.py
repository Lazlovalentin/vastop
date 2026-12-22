"""Entry point of the tunnel process: ``python -m vastai_operator.cloudflare``."""

from __future__ import annotations

import logging
import os

import kopf

from .. import leadership, metrics
from ..config import CONFIG
from . import controller  # noqa: F401 -- registers the handlers
from .metrics import TunnelCollector


def main() -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    if CONFIG.cloudflare is None or not os.getenv(CONFIG.cloudflare_token_env):
        raise SystemExit(f"VAST_CLOUDFLARE and {CONFIG.cloudflare_token_env} are required")
    collector = TunnelCollector(metrics.InstanceLister().tunnels, leadership.is_active)
    metrics.serve_or_warn(collector=collector)
    kopf.run(standalone=True, clusterwide=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
