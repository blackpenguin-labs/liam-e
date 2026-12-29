from timeit import repeat

import pytest

from db.accessors.mail_message import _parse_search


def test_search_parsing_time_scales_with_query_length():
    def fastest_parse(length):
        query = "receipt".ljust(length, "\u00a0")
        # Use the fastest of several batches to reduce the effect of scheduling delays.
        return min(repeat(lambda: _parse_search(query), number=3, repeat=3))

    short = fastest_parse(4_000)
    long = fastest_parse(32_000)
    assert long < 16 * short, f"8× longer query took {long / short:.1f}× as long to parse"


@pytest.mark.parametrize("query, expected", [
    ("receipt\u00a0 \t! -draft", []),
    ("receipt\x1c -draft", []),
    ("receipt \t! -draft", [[("receipt", False), ("draft", True)]]),
    ('"receipt\u00a0 -draft"', [[("receipt\u00a0 -draft", False)]]),
    ("receipt --draft or invoice", [[("invoice", False)]]),
])
def test_exclusion_rules_at_whitespace_and_quote_boundaries(query, expected):
    assert [[(item.text, item.negated) for item in group] for group in _parse_search(query)] == expected
