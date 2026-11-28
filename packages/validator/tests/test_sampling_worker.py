from typing import TYPE_CHECKING

from mahjong.hand_calculating.divider import HandDivider
from validator import sampling_worker
from validator.batch import run_batch

if TYPE_CHECKING:
    from collections.abc import Callable

    import pytest
    from corpus.models import ScoringCase
    from validator.batch import PreparedCall
    from validator.selection import SelectedCase


def test_sampling_starts_each_batch_cold_and_times_only_calculation(
    monkeypatch: pytest.MonkeyPatch, load_case: Callable[..., ScoringCase]
) -> None:
    times = iter([0, 600_000_000, 10_000_000_000, 10_600_000_000])
    monkeypatch.setattr(
        sampling_worker, "perf_counter_ns", lambda: next(times)
    )
    batches = []
    divider = HandDivider._divide_hand_impl  # noqa: SLF001

    def check_batch(calls: list[PreparedCall]) -> None:
        assert divider.cache_info().currsize == 0
        run_batch(calls)
        assert divider.cache_info().hits > 0
        batches.append(calls)

    monkeypatch.setattr(sampling_worker, "run_batch", check_batch)
    case = load_case()
    selected: list[SelectedCase] = [(1, case), (2, case)]
    assert sampling_worker.sample_batches(selected, 1.0) == (2, 1_200_000_000)
    assert batches[0][0][2] is not batches[1][0][2]
