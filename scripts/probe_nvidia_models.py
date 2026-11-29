#!/usr/bin/env python3
"""Perform a minimal live availability check for configured NVIDIA models.

The probe deliberately sends only the user message "Hi". It never prints
credentials or request bodies. The NVIDIA key is resolved from the usual
Hermes credential-pool reference or the NVIDIA_API_KEY environment variable in
config/race-models.yaml.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

from race_proxy_core import build_backends_from_config, load_config

NVIDIA_BASE_URL = "https://integrate.api.nvidia.com/v1"
PING_PAYLOAD = {
    "messages": [{"role": "user", "content": "Hi"}],
    "max_tokens": 20,
    "stream": False,
}


def main() -> int:
    parser = argparse.ArgumentParser(description="Ping configured NVIDIA models with 'Hi'.")
    parser.add_argument("--timeout", type=float, default=20.0)
    args = parser.parse_args()

    config = load_config(str(PROJECT / "config" / "race_proxy_toolchain.local.yaml"))
    backends = [
        backend for backend in build_backends_from_config(config)
        if backend.base_url == NVIDIA_BASE_URL
    ]
    if not backends:
        print(json.dumps({
            "ok": False,
            "error": "No NVIDIA backend is enabled; add an nvidia credential to the Hermes pool first.",
        }))
        return 2

    results = []
    for backend in backends:
        result = backend.call(PING_PAYLOAD, args.timeout)
        results.append({
            "model": backend.model,
            "ok": result["ok"],
            "status_code": result.get("status_code"),
            "latency_seconds": round(result["latency"], 3),
            "error": result.get("error"),
        })
    print(json.dumps({"probe": "Hi", "results": results}, indent=2))
    return 0 if all(item["ok"] for item in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
