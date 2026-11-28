import gc
import json
import os
import sys
from pathlib import Path
from time import perf_counter_ns
from typing import TYPE_CHECKING

from validator.batch import run_batch
from validator.preparation import prepare_cold_batch

if TYPE_CHECKING:
    from validator.selection import SelectedCase


def wait_for_sampling() -> bool:
    return sys.stdin.readline() == "start\n"


def sample_batches(
    selected: list[SelectedCase], min_seconds: float
) -> tuple[int, int]:
    elapsed_ns = 0
    repetitions = 0
    while True:
        calls = prepare_cold_batch(selected)
        start = perf_counter_ns()
        run_batch(calls)
        repetitions += 1
        elapsed_ns += perf_counter_ns() - start
        if elapsed_ns / 1_000_000_000 >= min_seconds:
            return repetitions, elapsed_ns


def _run(request_path: Path) -> None:
    request = json.loads(request_path.read_text(encoding="utf-8"))
    selected = request["selected"]
    run_batch(prepare_cold_batch(selected))
    gc_enabled = gc.isenabled()
    sys.stdout.write(f"ready {os.getpid()}\n")
    sys.stdout.flush()
    if wait_for_sampling():
        repetitions, elapsed_ns = sample_batches(
            selected, request["min_seconds"]
        )
        sys.stdout.write(
            json.dumps(
                {
                    "repetitions": repetitions,
                    "elapsed_ns": elapsed_ns,
                    "gc_enabled": gc_enabled,
                }
            )
            + "\n",
        )


if __name__ == "__main__":
    _run(Path(sys.argv[1]))
