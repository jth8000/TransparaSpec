import itertools

import pytest

from tspec_ml.chunking import OVERLAP, WINDOW, windows


@pytest.mark.parametrize("n", [1, 399, 400, 401, 750, 751, 1000, 20_000])
def test_every_token_is_in_a_window_and_no_window_is_too_long(n):
    ids = list(range(n))
    out = windows(ids)
    assert all(len(w) <= WINDOW for w in out)
    assert sorted({i for w in out for i in w}) == ids
    # Consecutive windows share exactly OVERLAP tokens.
    for a, b in itertools.pairwise(out):
        assert a[-OVERLAP:] == b[:OVERLAP]


def test_a_text_that_fits_is_one_window_and_an_empty_one_is_none():
    assert windows(list(range(WINDOW))) == [list(range(WINDOW))]
    assert windows([]) == []


def test_the_longest_text_the_service_takes_is_a_bounded_number_of_windows():
    # max_text_chars is 20,000 code points; no tokenizer makes more tokens than that.
    assert len(windows(list(range(20_000)))) == 57


def test_overlap_must_be_smaller_than_the_window():
    with pytest.raises(ValueError):
        windows([1, 2, 3], size=2, overlap=2)
