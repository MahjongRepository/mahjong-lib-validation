import gc
import json
import subprocess
import sys
from _remote_debugging import (
    FrameInfo,
    InterpreterInfo,
    LocationInfo,
    ThreadInfo,
)
from contextlib import contextmanager
from pathlib import Path
from profiling.sampling.binary_collector import BinaryCollector  # ty: ignore[import-not-found]
from profiling.tracing import Profile
from pstats import Stats
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
from validator import sampling_profile, sampling_worker
from validator.batch import run_batch
from validator.cli import main

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from subprocess import Popen

    from corpus.models import ScoringCase
    from validator.models import SamplingResult
    from validator.selection import SelectedCase


@pytest.mark.parametrize("method", ["tracing", "sampling"])
def test_empty_selection_publishes_only_preflight_diagnostics(
    load_case: Callable[..., ScoringCase],
    save_dataset: Callable[[Path, list[ScoringCase]], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
) -> None:
    dataset = save_dataset(tmp_path / "corpus", [load_case()])
    output = tmp_path / "result"

    def unexpected_collection(*_args: object, **_kwargs: object) -> None:
        pytest.fail("empty selection must not start collection")

    monkeypatch.setattr(
        "validator.profiling._collect_tracing", unexpected_collection
    )
    monkeypatch.setattr(
        "validator.profiling.collect_sampling", unexpected_collection
    )
    assert (
        main(
            [
                "profile",
                str(dataset),
                "--limit",
                "1",
                "--method",
                method,
                "--case-id",
                "missing",
                "--output",
                str(output),
            ]
        )
        == 1
    )
    assert {path.name for path in output.iterdir()} == {
        "summary.json",
        "cases.jsonl",
    }
    summary = json.loads((output / "summary.json").read_text(encoding="utf-8"))
    assert (output / "cases.jsonl").read_bytes() == b""
    assert summary["method"] == method
    assert summary["exit_code"] == 1
    assert summary["complete"] is False
    assert summary["preflight"]["exit_code"] == 1
    assert summary["preflight"]["selected_count"] == 0
    assert summary["processed_count"] == 0
    assert summary["elapsed_ns"] is None
    if method == "tracing":
        assert "sample_count" not in summary
        assert summary["settings"] == {
            "warmup_batches": 0,
            "reuse_inputs": False,
            "cache": "cleared_before_batch",
            "gc_enabled": gc.isenabled(),
        }
    else:
        assert summary["sample_count"] == 0
        assert summary["settings"] == {
            "warmup_batches": 1,
            "reuse_inputs": False,
            "cache": "cleared_before_batch",
            "gc_enabled": gc.isenabled(),
            "min_seconds": 3.0,
            "sampling_rate_hz": 1000,
            "synchronization_frames": ["wait_for_sampling"],
        }


def test_tracing_collects_only_the_prepared_scoring_batch(
    load_case: Callable[..., ScoringCase],
    save_dataset: Callable[[Path, list[ScoringCase]], Path],
    tmp_path: Path,
) -> None:
    dataset = save_dataset(tmp_path / "corpus", [load_case(), load_case()])
    output = tmp_path / "result"
    assert (
        main(
            [
                "profile",
                str(dataset),
                "--limit",
                "1",
                "--method",
                "tracing",
                "--output",
                str(output),
            ]
        )
        == 0
    )

    summary = json.loads((output / "summary.json").read_text(encoding="utf-8"))
    assert summary["complete"] is True
    assert "sample_count" not in summary
    assert summary["case_count"] == summary["processed_count"] == 1
    assert summary["repetitions"] == 1
    assert summary["preflight"]["scanned_count"] == 2
    assert summary["elapsed_ns"] >= 0

    stats = Stats(str(output / "profile.pstats"))
    functions = stats.get_stats_profile().func_profiles
    assert functions["estimate_hand_value"].ncalls == "1"
    assert "_divide_hand_impl" in functions
    assert not {
        "prepare_cold_batch",
        "read_dataset",
        "prepare_hand",
        "prepare_scoring_case",
        "prepare_calculation",
        "validate_case",
        "dump_stats",
        "write_text",
    }.intersection(functions)


def test_sampling_publishes_html_and_worker_results(
    load_case: Callable[..., ScoringCase],
    save_dataset: Callable[[Path, list[ScoringCase]], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = load_case()
    dataset = save_dataset(tmp_path / "corpus", [case, case])
    output = tmp_path / "result"
    html = "<html>sample_batches</html>"
    worker_gc_enabled = not gc.isenabled()

    def collect(
        selected: list[SelectedCase],
        path: Path,
        *,
        min_seconds: float,
        rate_hz: int,
    ) -> SamplingResult:
        assert selected == [(1, case)]
        assert min_seconds == 0.5
        assert rate_hz == 1200
        path.write_text(html, encoding="utf-8")
        return {
            "repetitions": 2,
            "elapsed_ns": 500_000_000,
            "sample_count": 42,
            "gc_enabled": worker_gc_enabled,
        }

    monkeypatch.setattr("validator.profiling.collect_sampling", collect)
    assert (
        main(
            [
                "profile",
                str(dataset),
                "--limit",
                "1",
                "--method",
                "sampling",
                "--min-seconds",
                "0.5",
                "--sampling-rate",
                "1200",
                "--output",
                str(output),
            ]
        )
        == 0
    )
    assert {path.name for path in output.iterdir()} == {
        "cases.jsonl",
        "profile.html",
        "summary.json",
    }
    assert (output / "profile.html").read_text(encoding="utf-8") == html
    summary = json.loads((output / "summary.json").read_bytes())
    assert summary["complete"] is True
    assert summary["sample_count"] == 42
    assert summary["elapsed_ns"] == 500_000_000
    assert summary["case_count"] == 1
    assert summary["repetitions"] == summary["processed_count"] == 2
    assert summary["settings"] == {
        "warmup_batches": 1,
        "reuse_inputs": False,
        "cache": "cleared_before_batch",
        "gc_enabled": worker_gc_enabled,
        "min_seconds": 0.5,
        "sampling_rate_hz": 1200,
        "synchronization_frames": ["wait_for_sampling"],
    }


def test_unavailable_method_is_reported_without_publication(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    output = tmp_path / "result"
    assert (
        main(
            [
                "profile",
                str(tmp_path / "missing"),
                "--limit",
                "1",
                "--method",
                "unknown",
                "--output",
                str(output),
            ]
        )
        == 2
    )
    diagnostic = capsys.readouterr().err
    assert "unknown" in diagnostic
    assert "--method tracing" in diagnostic
    assert not output.exists()


def test_sampling_waits_for_a_batch_longer_than_attach_timeout(
    load_case: Callable[..., ScoringCase],
    save_dataset: Callable[[Path, list[ScoringCase]], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dataset = save_dataset(tmp_path / "corpus", [load_case()])
    output = tmp_path / "result"
    now_ns = 0

    def long_calculation() -> None:
        nonlocal now_ns
        now_ns += 35_000_000_000

    monkeypatch.setattr(sampling_worker, "perf_counter_ns", lambda: now_ns)
    monkeypatch.setattr(
        sampling_worker,
        "prepare_cold_batch",
        lambda _: [(1, "case", long_calculation)],
    )

    @contextmanager
    def spawn(
        command: list[str], log: Path, *, send_start: bool = False
    ) -> Generator[Popen[str]]:
        process = Mock(spec=subprocess.Popen)
        process.poll.return_value = None
        if send_start:
            process.stdin = Mock()
            log.write_text("ready 123\n", encoding="utf-8")

            def wait(timeout: float | None = None) -> int:
                process.stdin.write.assert_called_once_with("start\n")
                repetitions, elapsed_ns = sampling_worker.sample_batches(
                    [], 3.0
                )
                if (
                    timeout is not None
                    and elapsed_ns / 1_000_000_000 > timeout
                ):
                    raise subprocess.TimeoutExpired(command, timeout)
                log.write_text(
                    json.dumps(
                        {
                            "repetitions": repetitions,
                            "elapsed_ns": elapsed_ns,
                            "gc_enabled": True,
                        }
                    ),
                    encoding="utf-8",
                )
                return 0

            process.wait.side_effect = wait
        else:
            log.write_text(
                "N=1\nFlamegraph data: 1 root function, 1 total sample,\n",
                encoding="utf-8",
            )
            writer = BinaryCollector(command[-1], 1000)
            code = run_batch.__code__
            for name in ("prepare_cold_batch", code.co_name, code.co_name):
                location = LocationInfo((1, 1, 0, 0))
                frame = FrameInfo((code.co_filename, location, name, None))
                root = FrameInfo((__file__, location, "worker", None))
                thread = ThreadInfo((1, 0, [frame, root]))
                writer.collect([InterpreterInfo((0, [thread]))])
            writer.export()
            process.wait.return_value = 0
        yield process

    monkeypatch.setattr(sampling_profile, "_process", spawn)
    assert (
        main(
            [
                "profile",
                str(dataset),
                "--limit",
                "1",
                "--method",
                "sampling",
                "--min-seconds",
                "3",
                "--output",
                str(output),
            ]
        )
        == 0
    )
    summary = json.loads((output / "summary.json").read_bytes())
    assert summary["complete"] is True
    assert summary["repetitions"] == 1
    assert summary["elapsed_ns"] == 35_000_000_000
    assert summary["sample_count"] == 2
    html = (output / "profile.html").read_text(encoding="utf-8")
    assert "run_batch" in html
    assert "prepare_cold_batch" not in html


def test_sampling_attach_failure_does_not_publish(
    load_case: Callable[..., ScoringCase],
    save_dataset: Callable[[Path, list[ScoringCase]], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dataset = save_dataset(tmp_path / "corpus", [load_case()])
    output = tmp_path / "result"
    spawn = sampling_profile._process  # noqa: SLF001 -- simulate Tachyon denial
    processes = []

    @contextmanager
    def fail_attach(
        command: list[str], log: Path, *, send_start: bool = False
    ) -> Generator[Popen[str]]:
        if "profiling.sampling" in command:
            command = [
                sys.executable,
                "-c",
                "raise SystemExit('attach denied')",
            ]
        with spawn(command, log, send_start=send_start) as process:
            processes.append(process)
            yield process

    monkeypatch.setattr(sampling_profile, "_process", fail_attach)
    assert (
        main(
            [
                "profile",
                str(dataset),
                "--limit",
                "1",
                "--method",
                "sampling",
                "--output",
                str(output),
            ]
        )
        == 2
    )
    captured = capsys.readouterr()
    assert captured.out == ""
    diagnostic = captured.err
    assert "attach denied" in diagnostic
    assert "--method tracing" in diagnostic
    assert not output.exists()
    assert len(processes) == 2
    assert all(process.poll() is not None for process in processes)
    assert not list(tmp_path.glob(".validator-*"))


def test_failed_collection_write_does_not_publish(
    load_case: Callable[..., ScoringCase],
    save_dataset: Callable[[Path, list[ScoringCase]], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dataset = save_dataset(tmp_path / "corpus", [load_case()])
    output = tmp_path / "result"

    def broken_dump(_profiler: Profile, filename: str) -> None:
        Path(filename).write_bytes(b"partial")
        msg = "simulated dump failure"
        raise RuntimeError(msg)

    monkeypatch.setattr(Profile, "dump_stats", broken_dump)
    assert (
        main(
            [
                "profile",
                str(dataset),
                "--limit",
                "1",
                "--method",
                "tracing",
                "--output",
                str(output),
            ]
        )
        == 2
    )
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "simulated dump failure" in captured.err
    assert not output.exists()
