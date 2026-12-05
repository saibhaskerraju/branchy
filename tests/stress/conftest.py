"""Stress suite hooks: every test under tests/stress/ is marked `stress` (run
with `make stress`); shared helpers live in stress_helpers.py."""

from __future__ import annotations

from pathlib import Path

import pytest

from stress_helpers import STORE_KINDS


def pytest_collection_modifyitems(items):
    here = Path(__file__).parent
    for item in items:
        if here in Path(str(item.fspath)).parents:
            item.add_marker(pytest.mark.stress)


@pytest.fixture(params=STORE_KINDS)
def kind(request):
    return request.param
