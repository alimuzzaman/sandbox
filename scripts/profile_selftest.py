"""Opt-in Python suite timing experiment. The required gate is still ./sb selftest."""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import json
import math
from pathlib import Path
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]


def cases(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from cases(item)
        else:
            yield item


def partition(counts, weights, workers):
    """Assign whole modules longest first. Preserve discovery order during execution."""
    if len(counts) < workers:
        raise ValueError("too few modules for the requested workers")
    costs = {}
    for name, count in counts.items():
        # Missing timing data should not make one case cost an entire second.
        cost = weights.get(name, count * 0.1)
        if type(cost) not in (int, float) or not math.isfinite(cost) or cost <= 0:
            raise ValueError(f"invalid timing for {name}")
        costs[name] = cost
    loads = [0.0] * workers
    assignment = {}
    for name in sorted(costs, key=lambda name: (-costs[name], name)):
        slot = min(range(workers), key=loads.__getitem__)
        assignment[name] = slot
        loads[slot] += costs[name]
    return assignment


class TimedResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.seconds = collections.Counter()
        self.executed = []

    def startTest(self, test):
        self.executed.append(test.id())
        self.started = time.perf_counter()
        super().startTest(test)

    def stopTest(self, test):
        self.seconds[type(test).__module__] += time.perf_counter() - self.started
        super().stopTest(test)


def fixture_skips(selected, result):
    """unittest reports a skipped setup once, without starting the affected tests."""
    skipped = {case.id() for case, _ in result.skipped if not isinstance(case, unittest.TestCase)}
    return [test.id() for test in selected
            if f"setUpModule ({type(test).__module__})" in skipped
            or f"setUpClass ({unittest.util.strclass(type(test))})" in skipped]


def run_worker(index, workers, weights, destination):
    started = time.perf_counter()
    loader = unittest.TestLoader()
    tests = list(cases(loader.discover(str(ROOT / "tests"))))
    if loader.errors:
        raise RuntimeError("\n".join(loader.errors))
    counts = collections.Counter(type(test).__module__ for test in tests)
    slots = partition(counts, weights, workers)
    selected = [test for test in tests if slots[type(test).__module__] == index]
    discovered = [test.id() for test in tests]
    planned = [test.id() for test in selected]
    ready = time.perf_counter()
    runner = unittest.TextTestRunner(resultclass=TimedResult, verbosity=1)
    result = runner.run(unittest.TestSuite(selected))
    omitted = fixture_skips(selected, result)
    skipped_by_setup = set(omitted)
    expected = [name for name in planned if name not in skipped_by_setup]
    complete = result.executed == expected and result.testsRun == len(expected)
    report = {
        "discovered": discovered,
        "executed": result.executed,
        "fixture_skips": omitted,
        "skipped": [test.id() for test, _ in result.skipped],
        "ok": complete and result.wasSuccessful(),
        "discovery_seconds": ready - started,
        "run_seconds": time.perf_counter() - ready,
        "module_seconds": result.seconds,
    }
    with destination.open("x", encoding="utf-8") as stream:
        json.dump(report, stream)
    if not complete:
        print("Incomplete or reordered test execution", file=sys.stderr)
    return 0 if report["ok"] else 1


def combine(reports):
    discovered = reports[0]["discovered"]
    seen = collections.Counter()
    timings = {}
    skipped = []
    for report in reports:
        if (not report["ok"] or report["discovered"] != discovered
                or not (report["executed"] or report["fixture_skips"])):
            raise ValueError("worker failed, empty shard or inconsistent discovery")
        if timings.keys() & report["module_seconds"].keys():
            raise ValueError("module ran in more than one worker")
        timings.update(report["module_seconds"])
        seen.update(report["executed"])
        seen.update(report["fixture_skips"])
        skipped.extend(report["skipped"])
    if seen != collections.Counter(discovered):
        raise ValueError("worker executions differ from unittest discovery")
    return {
        "cases": len(discovered),
        "fixture_skips": sorted(case for r in reports for case in r["fixture_skips"]),
        "skipped": sorted(skipped),
        "module_seconds": timings,
        "workers": [{"cases": len(r["executed"]), "skips": len(r["skipped"]),
                     "discovery_seconds": r["discovery_seconds"], "run_seconds": r["run_seconds"]}
                    for r in reports],
    }


def launch(directory, index, workers):
    from tests.subprocess_support import run_test_process

    report = directory / f"worker-{index}.json"
    # Owner checks walk every ancestor of HOME. A private leaf under a
    # world-writable temp root is not equivalent to an isolated home.
    # Use the physical temp path so paths returned by Git compare directly.
    with (tempfile.TemporaryDirectory(prefix=".sbp-", dir=Path.home().resolve()) as home,
          tempfile.TemporaryDirectory(prefix="", dir=Path(tempfile.gettempdir()).resolve()) as tmp):
        env = {"HOME": home, "USERPROFILE": home, "TMPDIR": tmp, "TEMP": tmp, "TMP": tmp,
               "SANDBOX_HOME": str(Path(home) / "sandbox"), "PYTHONPATH": str(ROOT), "PYTHONUTF8": "1"}
        with (directory / f"worker-{index}.log").open("x", encoding="utf-8") as log:
            proc = run_test_process(
                [sys.executable, "-X", f"pycache_prefix={Path(tmp) / 'bytecode'}",
                 str(Path(__file__).resolve()), str(directory), "--workers", str(workers),
                 "--worker-index", str(index)],
                cwd=ROOT, env=env, timeout=2100, stdout=log, stderr=log,
            )
    if proc.returncode or not report.is_file():
        raise RuntimeError(f"worker {index} failed or did not finish, see {directory}/worker-{index}.log")
    return json.loads(report.read_text(encoding="utf-8"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="new directory for private logs and timings")
    parser.add_argument("--workers", type=int, choices=(1, 2), default=1)
    parser.add_argument("--baseline", type=Path, help="previous summary.json for module weights")
    parser.add_argument("--worker-index", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    directory = args.output.resolve()
    weights_path = directory / "weights.json"
    if args.worker_index is not None:
        if args.worker_index not in range(args.workers):
            parser.error("invalid worker index")
        index = args.worker_index
        return run_worker(index, args.workers, json.loads(weights_path.read_text(encoding="utf-8")),
                          directory / f"worker-{index}.json")
    started = time.perf_counter()
    weights = {}
    if args.baseline:
        weights = json.loads(args.baseline.read_text(encoding="utf-8"))["module_seconds"]
    directory.mkdir(mode=0o700)
    weights_path.write_text(json.dumps(weights), encoding="utf-8")
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        jobs = [pool.submit(launch, directory, index, args.workers) for index in range(args.workers)]
        summary = combine([job.result() for job in jobs])
    summary["wall_seconds"] = time.perf_counter() - started
    (directory / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f'{summary["cases"]} cases, {len(summary["skipped"])} skipped in {summary["wall_seconds"]:.2f}s')
    for name, seconds in sorted(summary["module_seconds"].items(), key=lambda item: -item[1])[:15]:
        print(f"{seconds:8.2f}s {name}")
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    sys.exit(main())
