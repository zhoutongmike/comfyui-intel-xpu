"""Transient pip network configuration for one updater run.

The configuration is passed explicitly to online pip subprocesses. It is never
written to pip configuration, the environment, transaction journals, or reports.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class PipNetworkConfig:
    """Optional per-run proxy and package-index override."""

    proxy: str | None = None
    index_url: str | None = None


def pip_network_args(network: PipNetworkConfig | None = None) -> list[str]:
    """Build explicit pip options without changing offline command behavior."""
    if network is None:
        return []

    args: list[str] = []
    if network.proxy:
        args.extend(["--proxy", network.proxy])
    if network.index_url:
        args.extend(["--index-url", network.index_url])
    return args
