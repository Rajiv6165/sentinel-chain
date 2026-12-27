import os
import sys
import pytest

# Ensure backend directory is in sys.path for test discovery and execution
backend_dir = os.path.abspath(os.path.dirname(__file__))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

# Ensure tests run deterministically and offline by default
os.environ.setdefault("SENTINEL_OFFLINE", "1")


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "network: opt-in live network tests (skipped by default unless -m network or SENTINEL_RUN_NETWORK_TESTS=1)",
    )


def pytest_collection_modifyitems(config, items):
    markexpr = (config.option.markexpr or "").strip()
    explicit_network = "network" in markexpr and "not network" not in markexpr
    env_opt_in = os.environ.get("SENTINEL_RUN_NETWORK_TESTS") == "1"
    if explicit_network or env_opt_in:
        return

    skip_network = pytest.mark.skip(
        reason="Opt-in network test skipped by default; run with -m network to enable"
    )
    for item in items:
        if "network" in item.keywords:
            item.add_marker(skip_network)
