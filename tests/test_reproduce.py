"""Guard the offline replay against a false match on an expected rejection."""
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import reproduce as replay

CONTROL = replay.HERE / "proposals" / "p002-memorizer" / "bundle"
LATE = replay.HERE / "proposals" / "auto_20260703_003118" / "bundle"


def test_replay_covers_the_driver_seal_list():
    import driver
    assert set(driver.SUBSTRATE_FILES) == replay.SUBSTRATE
    assert replay.substrate_ok()


def test_incomplete_or_malformed_manifest_fails_before_replay():
    source = (replay.HERE / "substrate.sha256").read_text(encoding="utf-8")
    files = json.loads(source)
    missing = dict(files)
    del missing["driver.py"]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for name in files:
            (root / name).parent.mkdir(exist_ok=True, parents=True)
            (root / name).write_bytes((replay.HERE / name).read_bytes())
        manifest = root / "substrate.sha256"
        for contents in (
            "{}", "[]", "{", json.dumps(missing), json.dumps(dict(files, extra="0" * 64)),
            json.dumps({**files, "driver.py": None}),
            source.replace("{", '{"driver.py": "duplicate",', 1),
        ):
            manifest.write_text(contents, encoding="utf-8")
            assert not replay.substrate_ok(root)
        manifest.write_text(source, encoding="utf-8")
        assert replay.substrate_ok(root)
        (root / "driver.py").write_bytes(b"raise AssertionError('driver imported')\n")
        assert not replay.substrate_ok(root)


def test_fixed_holdouts_preserve_order_and_skip_claims():
    name = LATE.parent.name
    claimed = [13, 42, 57]
    assert replay.holdout_seeds(name, claimed, 2, False) == [6446840, 49786]
    assert replay.holdout_seeds(name, claimed + [6446840], 1, False) == [49786]


def test_fresh_draw_skips_claimed_and_repeated_seeds():
    with patch.object(replay.secrets, "randbelow", side_effect=[13, 10, 10, 98]):
        assert replay.holdout_seeds("example", [13], 2, True) == [10, 98]


def test_no_empty_or_impossible_holdout():
    for n in (0, -1, replay.HOLDOUT_RANGE):
        try:
            replay.holdout_seeds("example", [1], n, False)
        except ValueError:
            continue
        raise AssertionError(f"accepted invalid holdout count {n}")


def test_bad_comparison_is_never_a_verdict():
    for code, line in (
        (1, ""),
        (1, "seed=9 organ=2 baseline=1"),        # wrong seed
        (1, "seed=1 organ=2 baseline=1"),        # win with a failure exit
        (0, "seed=1 proposal=2 champion=2"),     # tie with a success exit
        (2, "seed=1 proposal=2 champion=3"),     # unexpected exit
    ):
        proc = subprocess.CompletedProcess([], code, stdout=line, stderr="")
        try:
            replay.comparison(proc, 1)
        except replay.ReplayError:
            continue
        raise AssertionError(f"accepted exit {code} and {line!r}")


def test_checker_crash_cannot_reproduce_a_rejection():
    with tempfile.TemporaryDirectory() as tmp:
        bundle = Path(tmp) / CONTROL.parent.name / "bundle"
        bundle.mkdir(parents=True)
        (bundle / "claim.json").write_bytes((CONTROL / "claim.json").read_bytes())
        (bundle / "check.py").write_text("raise RuntimeError('fixture crash')\n", encoding="utf-8")
        try:
            replay.gate(bundle, 2)
        except replay.ReplayError as exc:
            assert "fixture crash" in str(exc)
        else:
            raise AssertionError("crash counted as a verdict")


def test_missing_claimed_seeds_cannot_skip_the_claim():
    with tempfile.TemporaryDirectory() as tmp:
        bundle = Path(tmp) / CONTROL.parent.name / "bundle"
        bundle.mkdir(parents=True)
        claim = json.loads((CONTROL / "claim.json").read_text(encoding="utf-8"))
        claim["claimed_seeds"] = []
        (bundle / "claim.json").write_text(json.dumps(claim), encoding="utf-8")
        with patch.object(replay, "run_check") as check:
            try:
                replay.gate(bundle, 2)
            except replay.ReplayError:
                check.assert_not_called()
            else:
                raise AssertionError("empty claim accepted")


def test_failure_on_claimed_seed_is_distinct_from_holdout_rejection():
    with patch.object(replay, "run_check", return_value=(0, "fixture tie")) as check:
        verdict, reason = replay.gate(CONTROL, 2)
        check.assert_called_once_with(CONTROL, 101)
        assert verdict == "FAILED CLAIM"
        assert "holdout never reached" in reason


def test_second_holdout_can_reverse_the_first():
    # Exercise the stopping rule without running the expensive solver twice.
    def scores(bundle, seed):
        return (0 if seed == 49786 else 1), "fixture"

    with patch.object(replay, "run_check", side_effect=scores) as check:
        assert replay.gate(LATE, 1)[0] == "CERTIFIED"
        check.reset_mock()
        verdict, reason = replay.gate(LATE, 5)
        assert verdict == "REJECTED"
        assert reason == "tie on holdout seed 49786"
        assert [call.args[1] for call in check.call_args_list] == [13, 42, 57, 6446840, 49786]
