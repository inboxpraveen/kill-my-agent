"""postmortems/006-uncounted-tokens.md"""

import pytest

from tests.conftest import broken_rules
from tests.test_bad_neighbours import fake_server, run_with


@pytest.mark.parametrize("answer", [
    (200, '{"choices": [], "usage": {"total_tokens": 50000}}'),
    (200, '{"choices": [{"message": null}], "usage": {"total_tokens": 50000.0}}'),
    (500, '{"usage": {"total_tokens": 50000}}'),
])
def test_what_a_useless_answer_cost_still_counts(provider, answer):
    with fake_server(lambda *_: answer) as url:
        run = run_with(model_url=url)
    assert run["tokens"] == 50_000
    assert broken_rules(run["id"]) == {6}
