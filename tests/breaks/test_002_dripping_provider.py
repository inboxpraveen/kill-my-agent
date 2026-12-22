"""postmortems/002-dripping-provider.md"""

import time

import pytest

from tests.conftest import broken_rules
from tests.test_bad_neighbours import dripping_server, run_with


@pytest.mark.parametrize("where", ["headers", "body"])
def test_a_dripping_provider_is_cut_off(provider, where):
    with dripping_server(where) as url:
        started = time.monotonic()
        run = run_with(provider_url=url)
    assert run["status"] == "NEEDS_HUMAN"
    assert time.monotonic() - started < 25  # one uncut answer takes 30 seconds
    assert broken_rules(run["id"]) == set()
