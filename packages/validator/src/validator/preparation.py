import gc
from typing import TYPE_CHECKING, assert_never

from mahjong.hand_calculating.divider import HandDivider

from validator.adapter import (
    prepare_agari_call,
    prepare_calculation,
    prepare_scoring_case,
    prepare_shanten_call,
)

if TYPE_CHECKING:
    from validator.batch import PreparedCall
    from validator.selection import SelectedCase


def prepare_calls(selected: list[SelectedCase]) -> list[PreparedCall]:
    calls: list[PreparedCall] = []
    for position, case in selected:
        match case["case_type"]:
            case "scoring":
                calculate = prepare_calculation(prepare_scoring_case(case))
            case "agari":
                calculate = prepare_agari_call(case)
            case "shanten":
                calculate = prepare_shanten_call(case)
            case _ as case_type:
                assert_never(case_type)
        calls.append((position, case["case_id"], calculate))
    return calls


def prepare_cold_batch(selected: list[SelectedCase]) -> list[PreparedCall]:
    # mahjong exposes the cache only on the decorated divider method.
    HandDivider._divide_hand_impl.cache_clear()  # noqa: SLF001
    calls = prepare_calls(selected)
    gc.collect()
    return calls
