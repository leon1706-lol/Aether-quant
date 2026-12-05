"""retraining/__init__.py loads its public names on first use, so importing one light submodule stays light."""

from __future__ import annotations

import subprocess
import sys

import pytest

import retraining


def test_every_exported_name_resolves_and_is_cached():
    for name in retraining.__all__:
        value = getattr(retraining, name)
        assert value is not None and retraining.__dict__[name] is value
    assert set(retraining.__all__) <= set(dir(retraining))


def test_an_unknown_name_is_an_attribute_error():
    with pytest.raises(AttributeError, match="no attribute 'nothing_here'"):
        retraining.nothing_here  # noqa: B018


def test_importing_the_compute_options_does_not_import_pandas():
    code = "import sys, retraining.compute; sys.exit(1 if 'pandas' in sys.modules or 'torch' in sys.modules else 0)"
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0
