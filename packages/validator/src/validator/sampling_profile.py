import json
import re
import subprocess
import sys
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from typing import TYPE_CHECKING
lazy from profiling.sampling.binary_reader import BinaryReader  # ty: ignore[import-not-found]
lazy from profiling.sampling.stack_collector import FlamegraphCollector

from validator.batch import run_batch

if TYPE_CHECKING:
    from _remote_debugging import InterpreterInfo
    from collections.abc import Generator

    from validator.models import SamplingResult
    from validator.selection import SelectedCase


@contextmanager
def _process(
    command: list[str], log: Path, *, send_start: bool = False
) -> Generator[subprocess.Popen[str]]:
    with (
        log.open("w", encoding="utf-8") as stream,
        subprocess.Popen(  # noqa: S603 -- fixed Python modules, no shell
            command,
            stdin=subprocess.PIPE if send_start else subprocess.DEVNULL,
            stdout=stream,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
        ) as process,
    ):
        try:
            yield process
        finally:
            try:
                if process.stdin is not None:
                    process.stdin.close()
            finally:
                if process.poll() is None:
                    try:
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()


def _wait_for_log(
    process: subprocess.Popen[str], log: Path, pattern: str, timeout: float
) -> re.Match[str]:
    deadline = monotonic() + timeout
    while process.poll() is None and monotonic() < deadline:
        if match := re.search(
            pattern,
            log.read_text(encoding="utf-8", errors="replace"),
            re.MULTILINE,
        ):
            return match
        sleep(0.02)
    diagnostic = log.read_text(encoding="utf-8", errors="replace").strip()
    msg = diagnostic or "timed out waiting for profiler or worker readiness"
    raise OSError(msg)


def _check_exit(
    process: subprocess.Popen[str], log: Path, timeout: float | None = None
) -> str:
    code = process.wait(timeout=timeout)
    diagnostic = log.read_text(encoding="utf-8", errors="replace").strip()
    if code or "Interrupted by user." in diagnostic:
        msg = f"process exited with code {code}: {diagnostic}"
        raise OSError(msg)
    return diagnostic


def _export_calculation_samples(recording: Path, output: Path) -> int:
    code = run_batch.__code__

    class CalculationCollector:
        aggregating = True
        sample_count = 0

        def collect(
            self,
            stack_frames: list[InterpreterInfo],
            timestamps_us: list[int] | None = None,
        ) -> None:
            # Tachyon attaches to the worker's main thread only.
            if any(
                frame[2] == code.co_name and frame[0] == code.co_filename
                for interpreter in stack_frames
                for thread in interpreter.threads
                for frame in thread.frame_info
            ):
                flamegraph.collect(stack_frames, timestamps_us)
                self.sample_count += len(timestamps_us) if timestamps_us else 1

    with BinaryReader(str(recording)) as reader:
        flamegraph = FlamegraphCollector(
            reader.get_info()["sample_interval_us"]
        )
        collector = CalculationCollector()
        reader.replay_samples(collector)

    if not collector.sample_count:
        msg = "Tachyon did not capture samples from the calculation batch"
        raise OSError(msg)

    with redirect_stdout(sys.stderr):
        flamegraph.export(str(output))

    if not output.is_file():
        msg = "Tachyon could not export the calculation flamegraph"
        raise OSError(msg)

    return collector.sample_count


def _start_worker(worker: subprocess.Popen[str]) -> None:
    if worker.stdin is None:
        msg = "sampling worker has no control pipe"
        raise OSError(msg)
    worker.stdin.write("start\n")
    worker.stdin.flush()


def collect_sampling(
    selected: list[SelectedCase],
    output: Path,
    *,
    min_seconds: float,
    rate_hz: int,
) -> SamplingResult:
    python = [sys.executable, "-X", "utf8", "-u", "-m"]
    try:
        with TemporaryDirectory(
            dir=output.parent, prefix=".sampling-"
        ) as temp:
            scratch = Path(temp)
            request = scratch / "request.json"
            request.write_text(
                json.dumps({"selected": selected, "min_seconds": min_seconds}),
                encoding="utf-8",
            )
            worker_log = scratch / "worker.log"
            profiler_log = scratch / "tachyon.log"
            recording = scratch / "sampling.bin"
            with _process(
                [*python, "validator.sampling_worker", str(request)],
                worker_log,
                send_start=True,
            ) as worker:
                ready = _wait_for_log(
                    worker, worker_log, r"^ready ([0-9]+)$", 120
                )
                command = [
                    *python,
                    "profiling.sampling",
                    "attach",
                    ready[1],
                    "--realtime-stats",
                    "--binary",
                    "--sampling-rate",
                    str(rate_hz),
                    "--output",
                    str(recording),
                ]
                with _process(command, profiler_log) as profiler:
                    _wait_for_log(
                        profiler, profiler_log, r"\bN=[1-9][0-9]*", 30
                    )
                    _start_worker(worker)
                    # The worker checks min_seconds at batch boundaries.
                    worker_output = _check_exit(worker, worker_log)
                    _check_exit(profiler, profiler_log, 30)

            result: SamplingResult = json.loads(worker_output.splitlines()[-1])
            result["sample_count"] = _export_calculation_samples(
                recording, output
            )
            return result
    except (
        OSError,
        subprocess.SubprocessError,
        ValueError,
        OverflowError,
    ) as e:
        msg = f"sampling collection failed: {e}. Use --method tracing."
        raise OSError(msg) from e
