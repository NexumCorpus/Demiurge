"""Replay four frozen proposals against their recorded verdicts. Standard library only.

    python reproduce.py               # up to 5 fixed holdouts per proposal
    python reproduce.py --holdout 2   # use the live driver's count
    python reproduce.py --fresh       # draw a new sample (the verdict can change)

The offline mirror checks the substrate and runs the anchor and guard tests.
Each proposal must first win on all its claimed seeds. A rejection on holdout
reproduces only if a real score comparison then shows a tie or loss.

The fixed stream, derived from "demiurge-holdout-v1/<proposal>/<index>", is
public. It does not reconstruct the historical draw. See README.md for the
limits of fresh sampling and the role of the unpublished ledger.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOLDOUT_RANGE = 10_000_000
# Match the published driver's seal list without importing it before verification.
SUBSTRATE = {
    "driver.py", "DESIGN.md", "autoloop.py", "missions/m0.py", "missions/m1.py",
    "missions/m1_check.py", "missions/m2.py", "missions/m2_check.py",
}

# Expected verdict and claimed seeds from the four historical bundles.
EXPECTED = {
    "p001-dp-scheduler": ("CERTIFIED", [11, 22, 33]),          # 82317f2
    "p002-memorizer": ("REJECTED", [101, 202, 303]),          # 864e558, planted control
    "auto_20260702_233403": ("CERTIFIED", [1, 42, 1234]),     # 8b6717d
    "auto_20260703_003118": ("REJECTED", [13, 42, 57]),       # 5995575
}


def substrate_ok(root: Path = HERE) -> bool:
    """Require one digest per expected file, then hash only those paths."""
    def manifest(pairs):
        entries = dict(pairs)
        if len(entries) != len(pairs):
            raise ValueError("duplicate manifest entry")
        return entries

    try:
        text = (root / "substrate.sha256").read_text(encoding="utf-8")
        entries = json.loads(text, object_pairs_hook=manifest)
        if not isinstance(entries, dict) or entries.keys() != SUBSTRATE:
            raise ValueError(f"expected exactly {len(SUBSTRATE)} published substrate paths")
        for name in sorted(SUBSTRATE):
            digest = entries[name]
            if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
                raise ValueError(f"invalid SHA-256 for {name}")
            if hashlib.sha256((root / name).read_bytes()).hexdigest() != digest:
                raise ValueError(f"digest mismatch for {name}")
    except (OSError, ValueError) as exc:
        print(f"[verify] {exc}")
        return False
    print(f"[verify] substrate intact ({len(entries)} files)")
    return True


def run_tests(filename: str) -> tuple[int, int]:
    import importlib.util
    spec = importlib.util.spec_from_file_location(filename[:-3], HERE / "tests" / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    tests = [getattr(mod, n) for n in sorted(dir(mod)) if n.startswith("test_")]
    failed = 0
    for t in tests:
        out = io.StringIO()                  # the driver's own progress lines are noise here
        try:
            with contextlib.redirect_stdout(out):
                t()
        except Exception as e:  # noqa: BLE001 - report every anchor, then decide
            failed += 1
            print(f"  FAIL {t.__name__}: {e!r}")
            print(out.getvalue())
    return len(tests), failed


class ReplayError(RuntimeError):
    """The checker did not provide a usable comparison."""


# The frozen scripts insert a machine-specific checkout at the front of sys.path.
# Preload both sealed scorers from this copy in an isolated Python process first.
_RUNNER = """
import runpy, sys
sys.path.insert(0, sys.argv.pop(1))
from missions import m0, m1
runpy.run_path("check.py", run_name="__main__")
"""


def comparison(proc, seed: int) -> tuple[int, str]:
    """Validate the exact one-line formats of the two bundled checkers."""
    line = proc.stdout.strip()
    match = re.fullmatch(
        rf"seed={seed} (?:organ=(\d+) baseline=(\d+)|proposal=(\d+) champion=(\d+))",
        line,
    )
    if not match or proc.stderr.strip():
        detail = (proc.stderr.strip() or line or "no output")[-200:]
        raise ReplayError(f"seed {seed}, exit {proc.returncode}, invalid result: {detail}")
    ours, incumbent = (int(x) for x in match.groups() if x is not None)
    margin = ours - incumbent
    if proc.returncode != (0 if margin > 0 else 1):
        raise ReplayError(f"exit {proc.returncode} disagrees with {line}")
    outcome = "WIN" if margin > 0 else "TIE" if margin == 0 else "LOSS"
    return margin, f"{line}  {outcome} ({margin:+d})"


def run_check(bundle: Path, seed: int) -> tuple[int, str]:
    argv = [sys.executable, "-I", "-S", "-B", "-c", _RUNNER, str(HERE), str(seed)]
    proc = subprocess.run(argv, cwd=bundle, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=600)
    return comparison(proc, seed)


def holdout_seeds(name: str, claimed: list[int], n: int, fresh: bool) -> list[int]:
    """Sample outside the claimed list using the original fixed stream or a fresh draw."""
    if not 1 <= n <= HOLDOUT_RANGE - len(claimed):
        raise ValueError("holdout count out of range")
    used = set(claimed)
    seeds: list[int] = []
    i = 0
    while len(seeds) < n:
        if fresh:
            s = secrets.randbelow(HOLDOUT_RANGE)
        else:
            digest = hashlib.sha256(f"demiurge-holdout-v1/{name}/{i}".encode()).digest()
            s = int.from_bytes(digest[:8], "big") % HOLDOUT_RANGE
            i += 1
        if s not in used:
            used.add(s)
            seeds.append(s)
    return seeds


def gate(bundle: Path, n_holdout: int, fresh: bool = False) -> tuple[str, str]:
    claim = json.loads((bundle / "claim.json").read_text(encoding="utf-8"))
    name = bundle.parent.name
    claimed = claim["claimed_seeds"]
    if claimed != EXPECTED[name][1] or claim["check"] != ["python", "check.py", "{seed}"]:
        raise ReplayError("unexpected claimed seeds or checker command")
    holdouts = holdout_seeds(name, claimed, n_holdout, fresh)
    for kind, seeds in (("claimed", claimed), ("holdout", holdouts)):
        for s in seeds:
            margin, line = run_check(bundle, s)
            print(f"    {kind:7} {line}")
            if margin <= 0:
                reason = "tie" if margin == 0 else "loss"
                if kind == "claimed":
                    return "FAILED CLAIM", f"{reason} on claimed seed {s}, holdout never reached"
                return "REJECTED", f"{reason} on holdout seed {s}"
    return "CERTIFIED", f"won on {len(claimed)} claimed and {len(holdouts)} holdout seeds"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--holdout", type=int, default=5,
                    help="maximum holdouts per proposal (default 5, stop on tie or loss)")
    ap.add_argument("--fresh", action="store_true",
                    help="draw new holdout seeds instead of the fixed list (verdicts may change)")
    args = ap.parse_args()
    if not 1 <= args.holdout <= HOLDOUT_RANGE - 3:
        ap.error(f"--holdout must be between 1 and {HOLDOUT_RANGE - 3}")
    t0 = time.time()
    ok = True

    print("1. substrate")
    if not substrate_ok():
        print("REPRODUCE: FAIL (substrate mismatch; a fresh clone should never hit this)")
        return 1

    print("2. M2 anchor tests")
    n, failed = run_tests("test_m2.py")
    print(f"  {n - failed}/{n} pass")
    ok &= failed == 0

    print("3. driver and offline replay guard tests (no agent launch)")
    for filename in ("test_driver_guard.py", "test_reproduce.py"):
        n, failed = run_tests(filename)
        print(f"  {filename}  {n - failed}/{n} pass")
        ok &= failed == 0

    kind = "fresh" if args.fresh else "fixed"
    print(f"4. claimed seeds, then up to {args.holdout} {kind} holdouts per proposal")
    print("   A strict win is required on every seed. A tie stops the check.")
    for name, (expected, _) in EXPECTED.items():
        bundle = HERE / "proposals" / name / "bundle"
        print(f"  {name}")
        try:
            verdict, why = gate(bundle, args.holdout, args.fresh)
        except (ReplayError, subprocess.TimeoutExpired, OSError, ValueError, KeyError, TypeError) as exc:
            print(f"  ERROR {name}: {exc}")
            ok = False
            continue
        match = verdict == expected
        ok &= match
        print(f"  {'ok  ' if match else 'MISMATCH'} {name}: {verdict} ({why})")

    print(f"REPRODUCE: {'PASS' if ok else 'FAIL'} in {time.time() - t0:.1f} s")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
