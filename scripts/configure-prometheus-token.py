#!/usr/bin/env python3
"""Turn on /metrics authentication in a deployment checkout.

Prometheus has to send the backend's METRICS_TOKEN. The token file is not in git
and the committed prometheus.yml has no authorization block, so every fresh
checkout loses both. This script restores them from METRICS_TOKEN in the .env file:

* writes monitoring/prometheus/metrics_token
* adds the authorization block to the skylab-backend job and to the
  http_sd_configs that read /metrics/gateway-targets

Without METRICS_TOKEN it changes nothing. prometheus.yml is rewritten without its
comments, so run it on a deployment checkout, not on a working copy.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import yaml
from dotenv import dotenv_values

BACKEND_JOB = "skylab-backend"
GATEWAY_TARGETS_PATH = "/metrics/gateway-targets"
CREDENTIALS_FILE = "/etc/prometheus/metrics_token"


def add_authorization(config: dict) -> int:
    """Add the authorization block where the backend checks the token; return the count."""
    changed = 0
    for job in config.get("scrape_configs") or []:
        targets = [job] if job.get("job_name") == BACKEND_JOB else []
        targets += [
            discovery
            for discovery in job.get("http_sd_configs") or []
            if GATEWAY_TARGETS_PATH in str(discovery.get("url", ""))
        ]
        for target in targets:
            target["authorization"] = {
                "type": "Bearer",
                "credentials_file": CREDENTIALS_FILE,
            }
            changed += 1
    return changed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--env", type=Path, default=Path(".env"))
    parser.add_argument(
        "--config", type=Path, default=Path("monitoring/prometheus/prometheus.yml")
    )
    args = parser.parse_args(argv)

    if not args.env.is_file():
        print(f"{args.env} not found", file=sys.stderr)
        return 1
    token = (dotenv_values(args.env).get("METRICS_TOKEN") or "").strip()
    if not token:
        print("METRICS_TOKEN is not set; /metrics stays without authentication")
        return 0

    config = yaml.safe_load(args.config.read_text(encoding="utf-8"))
    jobs = {job.get("job_name") for job in config.get("scrape_configs") or []}
    if BACKEND_JOB not in jobs:
        print(f"{args.config} has no {BACKEND_JOB} job", file=sys.stderr)
        return 1
    changed = add_authorization(config)

    # Prometheus runs as another user in its container, so the file must be readable.
    token_file = args.config.parent / "metrics_token"
    token_file.write_text(token, encoding="utf-8", newline="")
    token_file.chmod(0o644)
    args.config.write_text(
        yaml.safe_dump(config, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
        newline="\n",
    )
    print(f"Prometheus sends METRICS_TOKEN in {changed} places")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
