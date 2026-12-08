"""Per-keyframe failure handling.

On MAK_020 (2027.2.1) the cut-point keyframes fit a degenerate scale-0
transform with a healthy-looking inlier ratio, and one bad keyframe used to
sink the whole shot. Now: degenerate fits are confidence 0, a failed keyframe
is reported instead of aborting, and the hook keeps the good keyframes while
naming the dropped ones — first / last explicitly.
"""

import importlib.util
import json
import math
import pathlib
import sys

import numpy as np
import pytest

import forge_cv.cli_solve as cli
import forge_cv.solver as solver
from forge_cv.types import AffineTransform

SCRIPTS = pathlib.Path(__file__).resolve().parent.parent / "scripts"


def _t(scale=0.5, conf=0.6, **kw):
    base = dict(frame_index=1, tx=10.0, ty=5.0, rotation=0.0,
                scale_x=scale, scale_y=scale, shear=0.0, confidence=conf)
    base.update(kw)
    return AffineTransform(**base)


# --- solver guard -----------------------------------------------------------

@pytest.mark.parametrize("t", [
    _t(scale=1e-6),                  # MAK_020 cut points: collapsed scale
    _t(scale=1e4),
    _t(tx=math.nan),
    _t(rotation=math.inf),
])
def test_degenerate_fit_has_zero_confidence(t):
    assert solver._reject_degenerate(t).confidence == 0.0


@pytest.mark.parametrize("t", [_t(scale=0.25), _t(scale=-0.83), _t(scale=4.0)])
def test_plausible_fit_passes_through(t):
    assert solver._reject_degenerate(t) is t


def test_solve_alignment_applies_guard(monkeypatch):
    monkeypatch.setattr(solver, "_solve_alignment", lambda *a, **k: _t(scale=0.0, conf=0.48))
    assert solver.solve_alignment(None, None).confidence == 0.0


# --- cli per-keyframe failures ---------------------------------------------

@pytest.fixture
def run(monkeypatch, capsys):
    def go(confs, mirror="auto"):
        """confs: per-frame confidence of the *unflipped* solve; flipped is 0.05."""
        it = iter(range(len(confs)))
        frame_conf = {}

        def fake_read(path, frame_idx, fps=23.976, *, assume_source=None):
            img = np.zeros((4, 8, 3), np.float32)
            img[:, 4:] = 1.0
            img[0, 1, 1] = frame_idx  # tag frame in an untouched pixel
            return img

        def fake_solve(ref_img, plate, frame_index, **_):
            flipped = plate[0, 0, 0] == 1.0
            src = int(plate[0, 1, 1] if not flipped else plate[0, -2, 1])
            c = 0.05 if flipped else frame_conf[src]
            return _t(conf=c, frame_index=frame_index)

        srcs = [1001 + 10 * i for i in range(len(confs))]
        frame_conf.update(zip(srcs, confs))
        monkeypatch.setattr(cli, "_read_frame", fake_read)
        monkeypatch.setattr(solver, "solve_alignment", fake_solve)
        monkeypatch.setattr(sys, "argv", [
            "cli_solve", "--source", "/s/p.[0977-1100].exr",
            "--source-frames", ",".join(map(str, srcs)),
            "--ref", "/r/ref.mp4", "--ref-frames", ",".join(str(s - 940) for s in srcs),
            "--source-width", "8", "--source-height", "4",
            "--output-width", "8", "--output-height", "4",
            "--record-in", "1", "--record-out", str(1 + 5 * (len(confs) - 1)),
            "--mirror", mirror])
        code = 0
        try:
            cli.main()
        except SystemExit as e:
            code = e.code
        out = json.loads(capsys.readouterr().out)
        return code, out

    return go


def test_failed_cut_points_reported_not_fatal(run):
    code, out = run([0.0, 0.4, 0.5, 0.0])
    assert code == 0
    frames = out["frames"]
    assert [f.get("failed", False) for f in frames] == [True, False, False, True]
    assert [f["source_frame"] for f in frames] == [1001, 1011, 1021, 1031]
    assert all("ref_frame" in f for f in frames)


def test_all_failed_keeps_error_contract_with_frames(run):
    code, out = run([0.0, 0.0])
    assert code == 1
    assert "error" in out and len(out["frames"]) == 2
    assert all(f["failed"] for f in out["frames"])


def test_degenerate_first_frame_does_not_decide_mirror(run):
    # kf1 has no real match: a flipped fit (0.05) must not "win" against 0.
    code, out = run([0.0, 0.6], mirror="auto")
    assert not any(f.get("mirrored") for f in out["frames"])


# --- hook partition ---------------------------------------------------------

def _hook():
    spec = importlib.util.spec_from_file_location(
        "fca_test", SCRIPTS / "forge_cv_align.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


HOOK = _hook()


def _kf(i, conf, failed=False):
    r = {"frame_index": i, "confidence": conf}
    if failed:
        r["failed"] = True
    return r


def test_partition_names_first_and_last():
    frames = [_kf(1, 0.0, True), _kf(5, 0.35), _kf(10, 0.19),
              _kf(15, 0.40), _kf(25, 0.0, True)]
    kept, dropped = HOOK._partition_keyframes(frames, 0.3)
    assert [k["frame_index"] for k in kept] == [5, 15]
    assert dropped == ["first kf 1 (no match)", "kf 10 (conf 19%)",
                       "last kf 25 (no match)"]


def test_partition_single_frame_is_only():
    kept, dropped = HOOK._partition_keyframes([_kf(1, 0.1)], 0.3)
    assert kept == [] and dropped == ["only kf 1 (conf 10%)"]


def test_partition_threshold_is_inclusive():
    kept, dropped = HOOK._partition_keyframes([_kf(1, 0.3), _kf(2, 0.29)], 0.3)
    assert [k["frame_index"] for k in kept] == [1]
    assert dropped == ["last kf 2 (conf 29%)"]
