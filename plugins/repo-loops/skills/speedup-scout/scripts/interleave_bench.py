# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Compare a baseline and a candidate checkout with interleaved timing runs.

Runs each command against directory A (baseline) and B (candidate) in a
shuffled ABBA order, so drift in machine load hits both sides alike. Reports
median, p10 and p90 wall time, the change in percent, and a noise band (the
standard error of the difference, from the median absolute deviation). A
change counts only above both the threshold and twice the noise. With
--metric instructions it also counts user-space instructions (perf stat, or
valgrind's cachegrind when perf is missing), which barely move with load and
make the better gate.

Usage:
    uv run interleave_bench.py --a ../base --b . \
        --cmd 'hook-env=mise hook-env -s bash' --rounds 40 --threshold 5
    uv run interleave_bench.py --a A --b B --cmd 'x=./tool {dir}/fixture' \
        --metric instructions --taskset 4-7 --compare-output --json
"""

from __future__ import annotations

import argparse
import json
import math
import os
import platform
import random
import re
import shlex
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Side:
    times: list[float] = field(default_factory=list)
    instructions: list[int] = field(default_factory=list)
    outputs: set[bytes] = field(default_factory=set)
    failures: int = 0


def quantile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = q * (len(ordered) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def mad(values: list[float]) -> float:
    med = statistics.median(values)
    return statistics.median(abs(v - med) for v in values)


def preflight() -> dict:
    info: dict = {
        "platform": platform.platform(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "cpus": os.cpu_count(),
    }
    try:
        info["loadavg_1m"] = round(os.getloadavg()[0], 2)
    except OSError:
        pass
    gov = Path("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor")
    if gov.exists():
        info["governor"] = gov.read_text().strip()
    iso = Path("/sys/devices/system/cpu/isolated")
    if iso.exists():
        info["isolated_cpus"] = iso.read_text().strip() or "none"
    cpuinfo = Path("/proc/cpuinfo")
    if cpuinfo.exists():
        match = re.search(r"^model name\s*:\s*(.+)$", cpuinfo.read_text(), re.MULTILINE)
        if match:
            info["cpu_model"] = match.group(1).strip()
    elif sys.platform == "darwin":
        out = subprocess.run(
            ["sysctl", "-n", "machdep.cpu.brand_string"],
            capture_output=True,
            text=True,
            check=False,
        )
        info["cpu_model"] = out.stdout.strip()
    warnings = []
    if info.get("loadavg_1m", 0) > max(1.0, (info["cpus"] or 1) * 0.25):
        warnings.append("machine is busy; wall times will be noisy")
    if info.get("governor") not in (None, "performance"):
        warnings.append(f"CPU governor is {info['governor']}, not performance")
    info["warnings"] = warnings
    return info


def instruction_counter() -> str | None:
    if sys.platform.startswith("linux") and shutil.which("perf"):
        probe = subprocess.run(
            ["perf", "stat", "-x,", "-e", "instructions:u", "true"],
            capture_output=True,
            text=True,
            check=False,
        )
        if (
            probe.returncode == 0
            and "instructions" in probe.stderr
            and "not supported" not in probe.stderr
        ):
            return "perf"
    if shutil.which("valgrind"):
        return "cachegrind"
    return None


def count_instructions(tool: str, argv: list[str], cwd: Path, env: dict) -> int | None:
    if tool == "perf":
        out = subprocess.run(
            ["perf", "stat", "-x,", "-e", "instructions:u", "--", *argv],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        for line in out.stderr.splitlines():
            parts = line.split(",")
            if (
                len(parts) > 2
                and parts[2].startswith("instructions")
                and parts[0].isdigit()
            ):
                return int(parts[0])
        return None
    with tempfile.TemporaryDirectory() as tmp:
        cg = Path(tmp) / "cg.out"
        subprocess.run(
            [
                "valgrind",
                "--tool=cachegrind",
                "--cache-sim=no",
                f"--cachegrind-out-file={cg}",
                *argv,
            ],
            cwd=cwd,
            env=env,
            capture_output=True,
            check=False,
        )
        if not cg.exists():
            return None
        for line in cg.read_text().splitlines():
            if line.startswith("summary:"):
                return int(line.split()[1])
    return None


def build_argv(template: str, directory: Path, taskset: str | None) -> list[str]:
    argv = shlex.split(template.replace("{dir}", shlex.quote(str(directory))))
    if taskset and shutil.which("taskset"):
        argv = ["taskset", "-c", taskset, *argv]
    return argv


def run_once(
    argv: list[str], cwd: Path, env: dict, keep_output: bool
) -> tuple[float, bytes | None, int]:
    start = time.perf_counter_ns()
    out = subprocess.run(
        argv,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    elapsed = (time.perf_counter_ns() - start) / 1e6
    return elapsed, (out.stdout if keep_output else None), out.returncode


def summarise(name: str, a: Side, b: Side, threshold: float) -> dict:
    res: dict = {"name": name, "failures": {"a": a.failures, "b": b.failures}}
    if not a.times or not b.times:
        res["verdict"] = "error: a side produced no successful runs"
        return res
    ma, mb = statistics.median(a.times), statistics.median(b.times)
    delta = (mb - ma) / ma * 100 if ma else 0.0

    # Noise: standard error of the difference of the two medians, in percent of
    # the baseline. MAD * 1.4826 estimates each side's standard deviation, and
    # the median's standard error is about 1.2533 * sd / sqrt(n).
    def se_pct(values: list[float]) -> float:
        sd = mad(values) * 1.4826
        return 1.2533 * sd / math.sqrt(len(values)) / ma * 100 if ma else 0.0

    noise = math.hypot(se_pct(a.times), se_pct(b.times))
    res["wall_ms"] = {
        "a": {
            "median": round(ma, 3),
            "p10": round(quantile(a.times, 0.1), 3),
            "p90": round(quantile(a.times, 0.9), 3),
        },
        "b": {
            "median": round(mb, 3),
            "p10": round(quantile(b.times, 0.1), 3),
            "p90": round(quantile(b.times, 0.9), 3),
        },
        "delta_pct": round(delta, 2),
        "noise_pct": round(noise, 2),
        "runs": {"a": len(a.times), "b": len(b.times)},
    }
    gate_delta = delta
    gate_noise = noise
    if a.instructions and b.instructions:
        ia, ib = statistics.median(a.instructions), statistics.median(b.instructions)
        idelta = (ib - ia) / ia * 100 if ia else 0.0
        res["instructions"] = {
            "a": int(ia),
            "b": int(ib),
            "delta_pct": round(idelta, 3),
        }
        # Instruction counts are near-deterministic, so they decide the verdict.
        gate_delta, gate_noise = idelta, 0.5
        res["gate"] = "instructions"
    else:
        res["gate"] = "wall time"
    if a.outputs or b.outputs:
        res["identical_output"] = a.outputs == b.outputs and len(a.outputs) == 1
    faster = -gate_delta
    if faster >= threshold and faster > 2 * gate_noise:
        res["verdict"] = "faster"
    elif gate_delta >= threshold and gate_delta > 2 * gate_noise:
        res["verdict"] = "slower"
    else:
        res["verdict"] = "no clear change"
    if res.get("identical_output") is False:
        res["verdict"] += " (outputs differ)"
    return res


def markdown(pre: dict, results: list[dict], args) -> str:
    lines = [
        f"Host: {pre.get('cpu_model', pre['machine'])}, {pre['cpus']} CPUs, {pre['platform']}",
        (
            f"Load {pre.get('loadavg_1m', '-')}, governor {pre.get('governor', '-')},"
            f" pinned to {args.taskset or 'none'}, {args.rounds} rounds after {args.warmup} warmups"
        ),
    ]
    for w in pre["warnings"]:
        lines.append(f"Warning: {w}")
    lines += [
        "",
        "| Command | A median ms | B median ms | Change | Noise | Instructions | Verdict |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in results:
        w = r.get("wall_ms")
        if not w:
            lines.append(f"| {r['name']} | - | - | - | - | - | {r['verdict']} |")
            continue
        ins = r.get("instructions")
        ins_txt = f"{ins['delta_pct']:+.2f}%" if ins else "-"
        lines.append(
            f"| {r['name']} | {w['a']['median']} | {w['b']['median']} | {w['delta_pct']:+.2f}% | "
            f"±{w['noise_pct']:.2f}% | {ins_txt} | {r['verdict']} |"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--a", type=Path, required=True, help="baseline checkout")
    p.add_argument("--b", type=Path, required=True, help="candidate checkout")
    p.add_argument(
        "--cmd",
        action="append",
        required=True,
        metavar="NAME=COMMAND",
        help="command to time; {dir} is replaced by the checkout path; runs with that checkout as cwd",
    )
    p.add_argument("--rounds", type=int, default=40)
    p.add_argument("--warmup", type=int, default=3)
    p.add_argument(
        "--threshold",
        type=float,
        default=5.0,
        help="smallest change in percent worth reporting",
    )
    p.add_argument("--metric", choices=["wall", "instructions"], default="wall")
    p.add_argument("--instruction-runs", type=int, default=3)
    p.add_argument("--taskset", help="CPU list for taskset -c (Linux only), e.g. 4-7")
    p.add_argument(
        "--compare-output",
        action="store_true",
        help="check stdout is byte-identical across A and B",
    )
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--json", action="store_true")
    args = p.parse_args(argv)

    dirs = {"a": args.a.resolve(), "b": args.b.resolve()}
    for d in dirs.values():
        if not d.is_dir():
            p.error(f"{d} is not a directory")
    env = dict(os.environ)
    pre = preflight()
    rng = random.Random(args.seed)
    counter = instruction_counter() if args.metric == "instructions" else None
    if args.metric == "instructions" and counter is None:
        pre["warnings"].append("no perf or valgrind; instruction counts skipped")
    pre["instruction_counter"] = counter

    results = []
    for spec in args.cmd:
        name, _, template = spec.partition("=")
        if not template:
            p.error(f"--cmd needs NAME=COMMAND, got {spec!r}")
        sides = {"a": Side(), "b": Side()}
        argvs = {k: build_argv(template, d, args.taskset) for k, d in dirs.items()}
        for _ in range(args.warmup):
            for k in ("a", "b"):
                run_once(argvs[k], dirs[k], env, False)
        for _ in range(args.rounds // 2 or 1):
            order = ["a", "b", "b", "a"] if rng.random() < 0.5 else ["b", "a", "a", "b"]
            for k in order:
                elapsed, out, code = run_once(
                    argvs[k], dirs[k], env, args.compare_output
                )
                if code != 0:
                    sides[k].failures += 1
                    continue
                sides[k].times.append(elapsed)
                if out is not None:
                    sides[k].outputs.add(out)
        if counter:
            for _ in range(args.instruction_runs):
                for k in ("a", "b"):
                    n = count_instructions(
                        counter, build_argv(template, dirs[k], None), dirs[k], env
                    )
                    if n is not None:
                        sides[k].instructions.append(n)
        results.append(summarise(name, sides["a"], sides["b"], args.threshold))

    if args.json:
        print(json.dumps({"preflight": pre, "results": results}, indent=2))
    else:
        print(markdown(pre, results, args))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
