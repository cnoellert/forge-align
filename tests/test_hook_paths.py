"""Hook-side sequence path parsing across Flame versions.

Flame 2027.2 changed ``PySegment.file_path`` for image sequences from the
literal first frame (``plate.1001.exr``) to a range (``plate.[1001-1010].exr``).
The hooks derive ``frame_offset`` from the first on-disk frame; when the old
regex silently failed to match the bracket form, ``frame_offset`` fell back to
0 and every solve read the wrong frames. These lock both forms down.
"""

import importlib.util
import pathlib
import sys
import types

import pytest

SCRIPTS = pathlib.Path(__file__).resolve().parent.parent / "scripts"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


HOOKS = [_load("forge_cv_align"), _load("forge_cv_timewarp")]

CASES = [
    ("/shots/plate.1001.exr", 1001),                 # <= 2027.1 literal
    ("/shots/plate.[1001-1010].exr", 1001),          # 2027.2 range
    ("/shots/plate_[0001-0240].dpx", 1),
    ("/shots/plate.[0990-1010].exr", 990),
    ("/shots/v2[a]/plate.[1001-1010].exr", 1001),    # brackets in dir ignored
    ("/shots/plate.[1001-1005,1007-1010].exr", 1001),
    ("/shots/plate.exr", None),                      # single still, no frame
    ("/shots/edit.mov", None),
]


@pytest.mark.parametrize("hook", HOOKS, ids=lambda m: m.__name__)
@pytest.mark.parametrize("path,expected", CASES)
def test_first_disk_frame(hook, path, expected):
    assert hook._first_disk_frame(path) == expected


def _fake_seg(file_path, source_in, head):
    frame = lambda f: types.SimpleNamespace(frame=f)  # noqa: E731
    return types.SimpleNamespace(
        effects=[],
        file_path=file_path,
        source_in=frame(source_in),
        source_out=frame(source_in + 9),
        record_in=frame(1),
        record_out=frame(10),
        head=head,
        source_width=1920,
        source_height=1080,
        get_colour_space=lambda: "ACEScg",
    )


@pytest.mark.parametrize("hook", HOOKS, ids=lambda m: m.__name__)
def test_frame_offset_same_for_literal_and_range(hook):
    # Media on disk 1001-1100, cut in at source 1011 with 10 frames of head:
    # source_in maps exactly onto disk frames, so frame_offset must be 0 —
    # and identical whichever path form Flame hands back.
    literal = hook._get_segment_info(_fake_seg("/s/plate.1001.exr", 1011, 10))
    ranged = hook._get_segment_info(_fake_seg("/s/plate.[1001-1100].exr", 1011, 10))
    assert literal["frame_offset"] == ranged["frame_offset"] == 0

    # Flame-side source numbering 1 (e.g. timecode-less), disk starts at 1001.
    ranged = hook._get_segment_info(_fake_seg("/s/plate.[1001-1100].exr", 11, 10))
    assert ranged["frame_offset"] == 11 - (1001 + 10)
