"""Tests of the proposed rule (shared.py). Not collected by the default suite:

    uv run pytest docs/track_b_ranking/test_shared.py
"""
import itertools
import random

from docs.track_b_ranking.shared import Shared, by_write, links, summarize


def test_only_writes_on_every_trail_count():
    assert summarize([{38, 40}, {38, 40, 46}, {38, 40}]) == Shared(3, 3, frozenset({38, 40}))


def test_missing_evidence_is_not_no_overlap():
    missing = summarize([set(), set()])
    disjoint = summarize([{38}, {46}])
    assert missing == Shared(2, 0, None)
    assert disjoint == Shared(2, 2, frozenset())
    assert summarize([]).on_every_trail is None


def test_a_run_without_a_trail_is_counted_and_removes_nothing():
    assert summarize([{38, 40}, set(), {40}]) == Shared(3, 2, frozenset({40}))


def test_neither_missing_nor_disjoint_evidence_links():
    clusters = {"a": summarize([{40}]), "b": summarize([set()]), "c": summarize([{40}, {46}])}
    assert links(clusters) == {}


def test_two_bugs_at_one_write_still_link():
    """The known false positive (bug B at line 40): why this must never merge."""
    clusters = {"shipped": summarize([{38, 40}] * 3), "bug_b": summarize([{40, 46}, {40}, set()])}
    assert links(clusters) == {("bug_b", "shipped"): frozenset({40})}


def test_links_are_not_transitive():
    clusters = {"a": summarize([{1, 2}]), "b": summarize([{2, 3}]), "c": summarize([{3, 4}])}
    assert set(links(clusters)) == {("a", "b"), ("b", "c")}


def test_random_batches_order_free_and_match_the_definition():
    rng = random.Random(125)
    for _ in range(2000):
        batch = {
            f"c{i}": [frozenset(rng.sample(range(6), rng.randint(0, 5))) for _ in range(rng.randint(1, 5))]
            for i in range(rng.randint(1, 5))
        }
        got = {k: summarize(v) for k, v in batch.items()}
        shuffled = list(batch.items())
        rng.shuffle(shuffled)
        again = {k: summarize(rng.sample(v, len(v))) for k, v in shuffled}
        assert again == got and links(again) == links(got)
        expected = {}
        for a, b in itertools.combinations(sorted(batch), 2):
            trails = [[r for r in batch[x] if r] for x in (a, b)]
            both = {w for w in range(6) if all(t and all(w in r for r in t) for t in trails)}
            if both:
                expected[a, b] = both
        assert links(got) == expected
        pairs: dict = {}
        for write, ids in by_write(got).items():
            for pair in itertools.combinations(ids, 2):
                pairs.setdefault(pair, set()).add(write)
        assert pairs == expected
        for shared in got.values():
            assert (shared.on_every_trail is None) == (shared.runs_with_trail == 0)
