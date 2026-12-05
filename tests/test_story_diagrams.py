"""The README story pictures match the router and are up to date."""

import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "tools" / "make_story_diagrams.py"


@pytest.mark.skipif(not SCRIPT.exists(), reason="tools/ is not in this copy (sdist)")
def test_story_diagrams_are_up_to_date():
    spec = importlib.util.spec_from_file_location("make_story_diagrams", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclasses look the module up
    spec.loader.exec_module(mod)
    files = mod.build()  # exits if the router places a message differently
    stale = [p.name for p, s in files.items()
             if not p.exists() or p.read_text(encoding="utf-8") != s]
    assert not stale, f"run `make diagrams`: {stale}"
    for p, s in files.items():
        if p.name.endswith("-animated.svg"):
            assert "<script" not in s and "@keyframes" in s and "prefers-reduced-motion" in s
