"""No-regression gate for historical mypy debt.

The baseline is debt accounting, not a claim that the repository is type-clean.
Existing (path, error-code) counts may shrink; new pairs or increases fail CI.

The baseline covers the shipped source packages plus the repo-root
`certification` harness. Run mypy from the repository root with `MYPYPATH=src`
so each file has one stable module identity (for example
`observation_window.foo`, never both that and `src.observation_window.foo`).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = ROOT / "src"
CONFIG_PATH = ROOT / "pyproject.toml"
BASELINE_PATH = ROOT / "scripts" / "mypy-baseline.json"
ERROR_RE = re.compile(r"^(.*?\.py):\d+(?::\d+)?: error: .*  \[([^\]]+)\]$")


def _run_mypy(args: list[str], *, cwd: Path) -> tuple[Counter[str], str, int]:
    env = dict(os.environ)
    env["MYPYPATH"] = os.pathsep.join(filter(None, (str(SRC_ROOT), env.get("MYPYPATH", ""))))
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "mypy",
            "--config-file",
            str(CONFIG_PATH),
            *args,
        ],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    output = "\n".join(part for part in (proc.stdout, proc.stderr) if part)
    counts: Counter[str] = Counter()
    for line in output.splitlines():
        match = ERROR_RE.match(line)
        if not match:
            continue
        path = cwd / Path(match.group(1))
        try:
            rel = path.resolve().relative_to(ROOT.resolve())
        except ValueError:
            rel = path
        counts[f"{rel.as_posix()}|{match.group(2)}"] += 1
    return counts, output, proc.returncode


def main() -> int:
    baseline_raw = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    allowed = Counter({str(k): int(v) for k, v in baseline_raw["entries"].items()})

    current, output, returncode = _run_mypy(
        [
            "--platform",
            "linux",
            "-p",
            "mind_runtime",
            "-p",
            "observation_window",
            "-p",
            "certification",
            "-p",
            "xiyue",
            "--exclude",
            r"^xiyue[/\\]tests[/\\]",
        ],
        cwd=ROOT,
    )
    baseline_total = sum(allowed.values())
    current_total = sum(current.values())
    if returncode not in {0, 1} or (returncode == 1 and current_total == 0):
        sys.stderr.write(output)
        return returncode

    regressions = [
        (key, count, allowed.get(key, 0))
        for key, count in sorted(current.items())
        if count > allowed.get(key, 0)
    ]
    print(f"Mypy debt: current={current_total}, baseline={baseline_total}")

    if regressions:
        print("Mypy baseline regressions:", file=sys.stderr)
        for key, count, limit in regressions:
            print(f"  {key}: current={count}, allowed={limit}", file=sys.stderr)
        print(f"\nRaw mypy output:\n{output}", file=sys.stderr)
        return 1

    reduced = baseline_total - current_total
    if reduced > 0:
        print(f"Historical mypy debt reduced by {reduced} finding(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
