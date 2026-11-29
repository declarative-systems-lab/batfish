#!/usr/bin/env python3
"""Compare Stage 4/5 subspecs per device, outside benchmark stage timings."""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import csv
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "speclens"))
from utils.util_smt import extract_smt_declarations  # noqa: E402

DIRECTORIES = ("4_subspec", "5_subspec_noscope")
LABELS = {"field": "Config Variable:", "line": "Line Group:"}
SOURCE_SUFFIX = re.compile(r"\s+\[from\s+[^\]]+\]$")


def read_subspecs(path: Path, level: str) -> dict[str, list[str]]:
    """Require complete numbered entries; preserve repeated location blocks."""
    lines = path.read_text(encoding="utf-8").splitlines()
    if not lines or lines[0].strip() != f"{level.title()}-Level Subspecs":
        raise ValueError(f"Missing {level} header in {path}")
    groups: dict[str, list[str]] = {}
    current = None
    awaiting_count = False
    index = 1
    while index < len(lines):
        line = lines[index].strip()
        index += 1
        if not line or set(line) <= {"-", "="}:
            continue
        if line.startswith(LABELS[level]):
            if awaiting_count:
                raise ValueError(f"Missing subspecs for {current} in {path}")
            current = line[len(LABELS[level]):].strip()
            if not current:
                raise ValueError(f"Empty location name in {path}")
            groups.setdefault(current, [])
            awaiting_count = True
            continue
        match = re.fullmatch(r"Subspecs\s*\((\d+)\):?", line)
        if match and current is not None and awaiting_count:
            count = int(match.group(1))
            if count == 0:
                raise ValueError(f"No result for {current} in {path}")
            for number in range(1, count + 1):
                if index >= len(lines):
                    raise ValueError(f"Truncated subspecs for {current} in {path}")
                entry = re.fullmatch(rf"\s*{number}\.\s+(.+)", lines[index])
                index += 1
                if not entry:
                    raise ValueError(f"Invalid subspec {number} for {current} in {path}")
                groups[current].append(entry.group(1).strip())
            awaiting_count = False
            continue
        if line == f"No {level}-level subspecs found." and not groups:
            if any(rest.strip() for rest in lines[index:]):
                raise ValueError(f"Unexpected content after empty report in {path}")
            return {}
        raise ValueError(f"Incomplete or unsupported subspec output in {path}: {line}")
    if awaiting_count or not groups:
        raise ValueError(f"Incomplete subspec output in {path}")
    return groups


def constraints(entries: list[str]) -> list[str]:
    parts = []
    for entry in entries:
        core = SOURCE_SUFFIX.sub("", entry).strip()
        if core == "empty":
            continue
        # Remove provenance only; keep every actual constraint in the AND.
        parts.extend(core.split(" AND "))
    return sorted({part.strip() for part in parts})


def conjunction(parts: list[str]) -> str:
    return "(and " + " ".join(parts) + ")" if parts else "true"


def solve(query: str, timeout: float) -> tuple[str, str]:
    try:
        process = subprocess.run(
            ["z3", "-smt2", "-in"], input=query, capture_output=True,
            text=True, timeout=timeout + 2,
        )
    except subprocess.TimeoutExpired:
        return "timeout", "Z3 exceeded the comparison timeout"
    except OSError as error:
        return "error", str(error)
    output = process.stdout.strip()
    if process.returncode or process.stderr.strip() or "(error" in output:
        return "error", (output + "\n" + process.stderr).strip()
    status = output.splitlines()[0] if output else ""
    return {"unsat": "equivalent", "sat": "different", "unknown": "unknown"}.get(status, "error"), output


def compare_device(case: Path, device: str, output: Path, timeout: float) -> list[dict]:
    results = []
    declarations = None
    for level in LABELS:
        groups = []
        try:
            for directory in DIRECTORIES:
                groups.append(read_subspecs(case / directory / f"{level}_level_subspecs_{device}.txt", level))
        except (OSError, ValueError) as error:
            results.append(dict(device=device, level=level, location=None, status="incomplete", detail=str(error)))
            continue
        left, right = groups
        for location in sorted(left.keys() | right.keys()):
            result = dict(device=device, level=level, location=location)
            if location not in left or location not in right:
                missing = DIRECTORIES[0 if location not in left else 1]
                results.append(dict(result, status="incomplete", detail=f"Location missing from {missing}"))
                continue
            left_parts, right_parts = constraints(left[location]), constraints(right[location])
            if not left_parts and not right_parts:
                results.append(dict(result, status="equivalent", method="both_empty"))
                continue
            if bool(left_parts) != bool(right_parts):
                results.append(dict(result, status="different", method="empty_mismatch",
                                    detail="empty/non-empty mismatch"))
                continue
            if left_parts == right_parts:
                results.append(dict(result, status="equivalent", method="identical"))
                continue
            if declarations is None:
                try:
                    source = case / "3_consistency_check" / f"satisfaction_check_{device}.smt2"
                    declarations = extract_smt_declarations(source.read_text(encoding="utf-8").splitlines())
                except OSError as error:
                    results.append(dict(result, status="incomplete", detail=str(error)))
                    continue
            query = "\n".join([
                f"(set-option :timeout {max(1, int(timeout * 1000))})",
                *declarations,
                f"(assert (xor {conjunction(left_parts)} {conjunction(right_parts)}))",
                "(check-sat)", "",
            ])
            status, detail = solve(query, timeout)
            result["status"] = status
            result["method"] = "z3"
            if status != "equivalent":
                token = hashlib.sha256(f"{device}\0{level}\0{location}".encode()).hexdigest()[:20]
                stem = f"{level}-{token}"
                query_path = output / f"{stem}.smt2"
                query_path.write_text(query + ("(get-model)\n" if status == "different" else ""), encoding="utf-8")
                result["query"] = query_path.name
                if status == "different":
                    model_status, model = solve(query + "(get-model)\n", timeout)
                    if model_status == "different":
                        model_path = output / f"{stem}.model.txt"
                        model_path.write_text(model, encoding="utf-8")
                        result["counterexample"] = model_path.name
                    else:
                        result["counterexample_error"] = model
                else:
                    result["detail"] = detail
            results.append(result)
    return results


def check_case(case: Path, output: Path, threads: int, timeout: float) -> dict:
    started = time.monotonic()
    output.mkdir(parents=True, exist_ok=True)
    issues = []
    try:
        devices = (case / "0_all_hostnames.txt").read_text(encoding="utf-8").splitlines()
        devices = [device.strip() for device in devices if device.strip()]
        if not devices or len(devices) != len(set(devices)):
            raise ValueError("Hostname list is empty or contains duplicates")
    except (OSError, ValueError) as error:
        devices = []
        issues.append(dict(device=None, level=None, location=None, status="incomplete", detail=str(error)))
    # A timeout may leave apparently complete files; it must not become a pass.
    timing = case / "benchmark_time.csv"
    if timing.exists():
        try:
            with timing.open(newline="", encoding="utf-8") as stream:
                rows = list(csv.DictReader(stream))
            if len(rows) != 1:
                raise ValueError("Expected one benchmark timing row")
            for column in ("step2.1", "step2.2", "step3.1", "step3.2"):
                value = rows[0].get(column, "")
                if not re.fullmatch(r"(?:\d+h )?(?:\d+m )?\d+(?:\.\d+)?s", value):
                    issues.append(dict(device=None, level=None, location=None, status="incomplete", detail=f"{column} did not complete: {value}"))
        except (OSError, ValueError, csv.Error) as error:
            issues.append(dict(device=None, level=None, location=None, status="incomplete", detail=str(error)))
    for directory in DIRECTORIES:
        for level in LABELS:
            prefix = f"{level}_level_subspecs_"
            for path in sorted((case / directory).glob(f"{prefix}*.txt")):
                device = path.name[len(prefix):-4]
                if device not in devices:
                    issues.append(dict(device=device, level=level, location=None, status="incomplete", detail=f"Unexpected device file: {path}"))
    results = list(issues)
    with ThreadPoolExecutor(max_workers=threads) as executor:
        for device_results in executor.map(lambda d: compare_device(case, d, output, timeout), devices):
            results.extend(device_results)
    counts = dict(Counter(result["status"] for result in results))
    report = dict(
        case=str(case.resolve()), directories=list(DIRECTORIES),
        comparison="Per-device/location AND; empty status must match; XOR for differing non-empty constraints; no added background assumptions",
        devices=len(devices), threads=threads, timeout_per_comparison_seconds=timeout,
        elapsed_seconds=round(time.monotonic() - started, 3),
        passed=bool(devices) and all(result["status"] == "equivalent" for result in results),
        counts=counts,
        methods=dict(Counter(result["method"] for result in results if "method" in result)),
        results=results,
    )
    (output / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def positive_int(value: str) -> int:
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", type=Path, help="SMT case containing 4_subspec/ and 5_subspec_noscope/")
    parser.add_argument("--threads", type=positive_int, default=1, help="concurrent device checks")
    parser.add_argument("--timeout", type=positive_int, default=30, help="seconds per SMT comparison (default: 30)")
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--label", help="benchmark/property case label for the summary line")
    parser.add_argument("--report-only", action="store_true", help="silently read an existing result without repeating verification")
    args = parser.parse_args(argv)
    output = args.output_dir or args.case / "subspec_equivalence"
    if args.report_only:
        try:
            report = json.loads((output / "report.json").read_text(encoding="utf-8"))
            return 0 if (report.get("case") == str(args.case.resolve()) and report.get("passed") is True) else 1
        except (OSError, ValueError, AttributeError):
            return 1
    report = check_case(args.case, output, args.threads, args.timeout)
    label = f" [{args.label}]" if args.label else ""
    if report["passed"]:
        print(f"[!] Completed: SubSpec and SubSpec_NS Equivalence Check for {report['devices']} Devices (field/line subspecs PASS){label}")
    else:
        failed = [item for item in report["results"] if item["status"] != "equivalent"]
        print(f"[✗] Failed: SubSpec and SubSpec_NS Equivalence Check ({len(failed)} different or unverified){label}")
        for item in failed:
            status = "empty/non-empty mismatch" if item.get("method") == "empty_mismatch" else item["status"]
            print(f"  {item['device'] or 'case'} | {item['level'] or '-'} | {item['location'] or '<output>'} | {status}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
