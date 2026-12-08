"""Mirror auto-detection in cli_solve.

Editorial can flop a shot relative to the plate. No similarity solve of the
unflipped plate can represent that, so `--mirror auto` probes the flipped plate
when the first frame is weak, holds the decision for every frame, and encodes
the mirror as a negative Action scaling/x. No real decode or feature matching
runs here: frames are tiny marker arrays and the solver is faked.
"""

import json
import sys

import numpy as np
import pytest

import forge_cv.cli_solve as cli
import forge_cv.solver as solver
from forge_cv.types import AffineTransform


def _plate():
    # Left half 0, right half 1: a horizontal flip is detectable at [0, 0].
    img = np.zeros((4, 8, 3), np.float32)
    img[:, 4:] = 1.0
    return img


def _is_flipped(img):
    return img[0, 0, 0] == 1.0


@pytest.fixture
def run(monkeypatch, capsys):
    """Run cli_solve.main with a fake solver; returns (frames, solve_calls)."""

    def go(*, plate_is_mirrored, normal_conf=0.06, mirrored_conf=0.6,
           mirror="auto", frames=(1010, 1070)):
        calls = []

        def fake_read(path, frame_idx, fps=23.976, *, assume_source=None):
            return _plate()

        def fake_solve(ref_img, plate, frame_index, **_):
            flipped = _is_flipped(plate)
            calls.append(flipped)
            good = flipped == plate_is_mirrored
            conf = mirrored_conf if (good and flipped) else (
                normal_conf if not flipped else 0.05)
            if good and not flipped:
                conf = 0.9
            return AffineTransform(frame_index=frame_index, tx=10.0, ty=5.0,
                                   rotation=0.0, scale_x=0.5, scale_y=0.5,
                                   shear=0.0, confidence=conf)

        monkeypatch.setattr(cli, "_read_frame", fake_read)
        monkeypatch.setattr(solver, "solve_alignment", fake_solve)
        argv = ["cli_solve", "--source", "/s/plate.[0977-1085].exr",
                "--source-frames", ",".join(map(str, frames)),
                "--ref", "/r/ref.mp4", "--ref-frames", ",".join(str(f - 736) for f in frames),
                "--source-width", "8", "--source-height", "4",
                "--output-width", "8", "--output-height", "4",
                "--record-in", "1", "--record-out", str(len(frames)),
                "--mirror", mirror]
        monkeypatch.setattr(sys, "argv", argv)
        cli.main()
        out = json.loads(capsys.readouterr().out)
        return (out["frames"] if "frames" in out else [out]), calls

    return go


def test_mirrored_plate_detected_and_written_as_negative_scale_x(run):
    frames, calls = run(plate_is_mirrored=True)
    assert all(f["mirrored"] for f in frames)
    assert all(f["scaling_x"] < 0 < f["scaling_y"] for f in frames)
    assert all(f["scaling_x"] == -f["scaling_y"] for f in frames)
    assert all(f["confidence"] == 0.6 for f in frames)
    # Frame 1: normal + probe. Frame 2: decision held, mirrored only.
    assert calls == [False, True, True]


def test_good_normal_solve_never_probes(run):
    frames, calls = run(plate_is_mirrored=False)
    assert not any(f["mirrored"] for f in frames)
    assert all(f["scaling_x"] > 0 for f in frames)
    assert calls == [False, False]


def test_weak_solve_without_mirror_gain_stays_unmirrored(run):
    # Both orientations weak (a genuinely bad match): keep the normal result.
    frames, calls = run(plate_is_mirrored=True, mirrored_conf=0.1, normal_conf=0.06)
    assert not any(f["mirrored"] for f in frames)
    assert calls == [False, True, False]


def test_mirror_off_never_probes(run):
    frames, calls = run(plate_is_mirrored=True, mirror="off")
    assert not any(f["mirrored"] for f in frames)
    assert True not in calls


def test_mirror_on_forces_flip_without_probe(run):
    frames, calls = run(plate_is_mirrored=True, mirror="on")
    assert all(f["mirrored"] and f["scaling_x"] < 0 for f in frames)
    assert calls == [True, True]


def test_mirror_keeps_position_identical_to_flipped_solve(run):
    # Flipping about the centre leaves the centre fixed, so position must be
    # exactly what to_flame_values gives for the flipped solve.
    from forge_cv.action_writer import to_flame_values
    frames, _ = run(plate_is_mirrored=True, frames=(1010,))
    t = AffineTransform(frame_index=1, tx=10.0, ty=5.0, rotation=0.0,
                        scale_x=0.5, scale_y=0.5, shear=0.0, confidence=0.6)
    fv = to_flame_values(t, plate_res=(8, 4), output_res=(8, 4), ref_res=(8, 4))
    assert frames[0]["position_x"] == fv["position/x"]
    assert frames[0]["position_y"] == fv["position/y"]
    assert frames[0]["scaling_x"] == -fv["scaling/x"]
