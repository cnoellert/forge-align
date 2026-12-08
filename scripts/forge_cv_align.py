"""FORGE CV Align — align plate segments to a reference using computer vision.

Flame timeline hook: right-click segments → FORGE → Transforms → CV Align.
Select one or more source plates + one reference (auto-detected by resolution).
Creates Action effects with scale/position/rotation keyframes.
"""

import datetime
import os
import re
import shutil
import sys
import tempfile
import traceback

LOG_PATH = "/tmp/forge_cv_align.log"


def _log(msg):
    line = f"{datetime.datetime.now().isoformat()}  {msg}\n"
    try:
        with open(LOG_PATH, "a") as f:
            f.write(line)
    except Exception:
        pass
    print(f"FORGE cv_align: {msg}")


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

# forge conda env Python — has cv2, numpy, and forge_cv installed via pip.
# Resolved from ~/.forge/config.yaml (written by install.sh).
# Fallback: ~/miniconda3/envs/forge/bin/python
def _read_forge_config():
    """Parse ~/.forge/config.yaml into a flat dict of scalar keys.

    Recognized keys: conda_python, red_backend, arri_backend. Missing
    keys map to empty strings. List values (deploy_targets) are skipped.
    """
    out = {"conda_python": "", "red_backend": "", "arri_backend": ""}
    config_path = os.path.expanduser("~/.forge/config.yaml")
    if not os.path.exists(config_path):
        return out
    try:
        with open(config_path) as f:
            for line in f:
                s = line.strip()
                if not s or s.startswith("#") or s.startswith("- "):
                    continue
                if ":" not in s:
                    continue
                key, _, value = s.partition(":")
                key = key.strip()
                if key in out:
                    out[key] = value.strip()
    except Exception:
        pass
    return out


_FORGE_CONFIG = _read_forge_config()


def _resolve_forge_python():
    """Return path to the conda Python configured for forge-align."""
    cp = _FORGE_CONFIG.get("conda_python", "")
    if cp and os.path.exists(cp):
        return cp
    for env_name in ("forge-cv", "forge"):
        for base in ("~/miniconda3", "~/anaconda3"):
            candidate = os.path.expanduser(f"{base}/envs/{env_name}/bin/python")
            if os.path.exists(candidate):
                return candidate
    return os.path.expanduser("~/miniconda3/envs/forge-cv/bin/python")

_FORGE_PYTHON = _resolve_forge_python()


def _resolve_flame_ocio_config():
    """Resolve the active Flame project's OCIO config path.

    Flame writes a symlink at ``{setups}/colour_mgmt/config.ocio`` pointing
    at the bundled or custom config selected in the project's colour
    management settings. Reading this is the authoritative source — no
    install-side config sync needed.

    Returns absolute path or None when no project / no config selected.
    """
    try:
        import flame  # available because the hook runs inside Flame
        proj = flame.project.current_project
        cfg = os.path.join(proj.setups_folder, "colour_mgmt", "config.ocio")
        if os.path.exists(cfg):
            return os.path.realpath(cfg)
    except Exception:
        pass
    return None


def _subprocess_env():
    """Return os.environ extended with vars the cli_solve subprocess needs.

    - FORGE_RED_REDLINE_PATH / FORGE_ARRI_ART_PATH from ~/.forge/config.yaml
      (forge-io's vendor-raw decode backends).
    - OCIO from the active Flame project's colour_mgmt/config.ocio
      (forge-io's working_space="sRGB" transform requires a config).

    ffmpeg/ffprobe for container decode (forge-io v0.4.0+) are resolved at the
    forge-io call boundary by forge_cv.extractor._ensure_ffmpeg_env, so they're
    covered for every entry point (hook / direct / smoke), not just here.

    Existing env values win over derived values, so a shell override still
    takes effect.
    """
    env = os.environ.copy()
    red = _FORGE_CONFIG.get("red_backend") or ""
    arri = _FORGE_CONFIG.get("arri_backend") or ""
    if red and not env.get("FORGE_RED_REDLINE_PATH") and not env.get("FORGE_RED_SDK_PATH"):
        env["FORGE_RED_REDLINE_PATH"] = red
    if arri and not env.get("FORGE_ARRI_ART_PATH") and not env.get("FORGE_ARRI_SDK_PATH"):
        env["FORGE_ARRI_ART_PATH"] = arri
    if not env.get("OCIO"):
        ocio = _resolve_flame_ocio_config()
        if ocio:
            env["OCIO"] = ocio
            _log(f"OCIO resolved from Flame project: {ocio}")
        else:
            _log("OCIO unresolved (Flame project has no colour_mgmt/config.ocio) — "
                 "cli_solve will error on working_space transforms")
    return env


def _resolve_bin(name):
    """Resolve a binary (e.g. ffprobe) from the same env as _FORGE_PYTHON."""
    env_bin = os.path.join(os.path.dirname(_FORGE_PYTHON), name)
    if os.path.exists(env_bin):
        return env_bin
    return name  # fall back to system PATH


# ---------------------------------------------------------------------------
# Menu registration
# ---------------------------------------------------------------------------

def get_timeline_custom_ui_actions():
    return [
        {
            "name": "FORGE",
            "hierarchy": [],
            "actions": [],
        },
        {
            "name": "Transforms",
            "hierarchy": ["FORGE"],
            "actions": [
                {
                    "name": "CV Align",
                    "order": 2,
                    "isVisible": _scope_cv_align,
                    "execute": _cv_align_dispatch,
                    "minimumVersion": "2025",
                },
            ],
        },
    ]


# ---------------------------------------------------------------------------
# Scoping
# ---------------------------------------------------------------------------

def _scope_cv_align(selection):
    """Show menu when 2 or more segments are selected."""
    import flame
    segments = [s for s in selection if isinstance(s, flame.PySegment)]
    return len(segments) >= 2


# ---------------------------------------------------------------------------
# Dispatch — mode dialog + multi-segment loop
# ---------------------------------------------------------------------------

def _cv_align_dispatch(selection):
    """Entry point: show settings dialog, then align all source segments."""
    import flame

    try:
        # Drop audio segments (0x0). Selecting a video segment also selects its
        # linked audio, and a 0x0 segment would win the smallest-res ref pick
        # and then fail create_effect("Action") as a "source".
        segments = [s for s in selection
                    if isinstance(s, flame.PySegment)
                    and s.source_width and s.source_height]
        if len(segments) < 2:
            flame.messages.show_in_dialog(
                title="FORGE CV Align",
                message="Select at least 2 segments:\none or more source plates + one reference.",
                type="error",
                buttons=["Ok"],
            )
            return

        # Auto-detect ref: smallest resolution → find its index in original list
        smallest = min(segments, key=lambda s: s.source_width * s.source_height)
        ref_idx = segments.index(smallest)
        # If all segments are same resolution, default to last selected
        if smallest.source_width == segments[0].source_width and \
           all(s.source_width == segments[0].source_width for s in segments):
            ref_idx = len(segments) - 1

        # Show settings dialog
        settings = _show_cv_align_dialog(segments, ref_idx)
        if settings is None:
            return

        ref_seg = segments[settings["ref_index"]]
        source_segs = [s for i, s in enumerate(segments) if i != settings["ref_index"]]
        detector = settings["detector"]
        mode = settings["mode"]
        solve_frames = settings["solve_frames"]
        every_n = settings["every_n"]
        round_half = settings["round_half"]

        ref_name = ref_seg.name.get_value()

        # Get sequence (output) resolution
        seq = flame.timeline.clip
        out_w = seq.width
        out_h = seq.height
        ref_info = _get_segment_info(ref_seg)
        ref_base = _compute_ref_base(ref_info)

        # FPS ratio: converts timeline frame offset → container frame index.
        # Ratio = 1.0 when fps matches (the common case) — no-op.
        seq_fps = _parse_flame_fps(str(seq.frame_rate))
        ref_fps = _probe_container_fps(ref_info["file_path"])
        if seq_fps and ref_fps and seq_fps > 0:
            ref_fps_ratio = ref_fps / seq_fps
            if abs(ref_fps_ratio - 1.0) > 0.001:
                _log(f"FPS mismatch: seq={seq_fps:.4f}, ref={ref_fps:.4f}, "
                     f"ratio={ref_fps_ratio:.6f}")
        else:
            ref_fps_ratio = 1.0

        _log(f"CV Align: {len(source_segs)} source(s), ref={ref_name}, "
             f"detector={detector}, mode={mode}, frames={solve_frames}, every_n={every_n}")

        # Process each source segment
        results_summary = []
        for source_seg in source_segs:
            source_name = source_seg.name.get_value()
            _log(f"--- Processing: {source_name} ---")

            try:
                result = _align_single_segment(
                    source_seg, ref_seg, ref_info, ref_base,
                    out_w, out_h, detector, mode, solve_frames, every_n,
                    ref_fps_ratio=ref_fps_ratio,
                    ref_fps=ref_fps or 23.976,
                    round_half=round_half,
                    min_confidence=settings["min_confidence"],
                )
                results_summary.append((source_name, result))
            except Exception:
                tb = traceback.format_exc()
                _log(f"Error on {source_name}:\n{tb}")
                results_summary.append((source_name, f"ERROR: {tb[-200:]}"))

        # Summary dialog
        msg = f"Reference: {ref_name}\nMode: {mode} ({solve_frames})\n\n"
        for name, result in results_summary:
            if isinstance(result, str):
                msg += f"{name}: {result}\n"
            else:
                kf_count = result.get("keyframes", 1)
                total = result.get("total", kf_count)
                conf = result.get("min_confidence", 0)
                scale = result.get("first_scale", 0)
                mirror = ", mirrored" if result.get("mirrored") else ""
                msg += (f"{name}: {kf_count}/{total} kf, scale={scale:.1f}%, "
                        f"conf={conf:.0%}{mirror}\n")
                if result.get("dropped"):
                    msg += "    dropped: " + "; ".join(result["dropped"]) + "\n"

        flame.messages.show_in_dialog(
            title="FORGE CV Align",
            message=msg,
            type="info",
            buttons=["Ok"],
        )

    except Exception:
        tb = traceback.format_exc()
        _log(f"_cv_align_dispatch EXCEPTION:\n{tb}")
        try:
            flame.messages.show_in_dialog(
                title="FORGE CV Align — Error",
                message=f"Unexpected error:\n{tb[-500:]}",
                type="error",
                buttons=["Ok"],
            )
        except Exception:
            pass


# ---------------------------------------------------------------------------
# PySide6 settings dialog
# ---------------------------------------------------------------------------

_SS = (
    "QDialog { background: #282c34; }"
    "QLabel { color: #ccc; font-size: 12px; }"
    "QComboBox { background: #1e2028; color: #ccc; "
    "  border: 1px solid #555; border-radius: 3px; "
    "  padding: 4px 8px; font-size: 12px; }"
    "QComboBox:focus { border: 1px solid #E87E24; }"
    "QComboBox QAbstractItemView { background: #1e2028; color: #ccc; "
    "  selection-background-color: #E87E24; }"
    "QSpinBox { background: #1e2028; color: #ccc; "
    "  border: 1px solid #555; border-radius: 3px; "
    "  padding: 4px 8px; font-size: 12px; }"
    "QSpinBox:focus { border: 1px solid #E87E24; }"
    "QSpinBox:disabled { background: #16181e; color: #555; "
    "  border: 1px solid #333; }"
)


def _show_cv_align_dialog(segments, default_ref_idx):
    """Show CV Align settings dialog. Returns settings dict or None if cancelled."""
    from PySide6.QtWidgets import (
        QDialog, QVBoxLayout, QHBoxLayout,
        QLabel, QComboBox, QSpinBox, QPushButton, QFrame,
    )
    from PySide6.QtCore import Qt

    result = {}

    dialog = QDialog()
    dialog.setWindowTitle("FORGE — CV Align")
    dialog.setMinimumWidth(420)
    dialog.setStyleSheet(_SS)

    layout = QVBoxLayout(dialog)
    layout.setContentsMargins(16, 14, 16, 14)
    layout.setSpacing(12)

    # ── Header ──
    header = QLabel("CV Align Settings")
    header.setStyleSheet("color: #E87E24; font-weight: bold; font-size: 14px;")
    layout.addWidget(header)

    seg_count = len(segments) - 1
    subtitle = QLabel(f"{seg_count} plate{'s' if seg_count != 1 else ''} → reference\n"
                      "Replaces any existing Action on the plate segments.")
    subtitle.setStyleSheet("color: #888; font-size: 11px;")
    layout.addWidget(subtitle)

    # ── Separator ──
    sep1 = QFrame()
    sep1.setFrameShape(QFrame.HLine)
    sep1.setStyleSheet("color: #3a3f4f;")
    layout.addWidget(sep1)

    # ── Reference selector ──
    def _field_row(label_text, widget):
        row = QHBoxLayout()
        row.setSpacing(8)
        lbl = QLabel(label_text)
        lbl.setFixedWidth(100)
        lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        lbl.setStyleSheet("color: #888; font-size: 11px;")
        row.addWidget(lbl)
        row.addWidget(widget)
        return row

    ref_combo = QComboBox()
    for seg in segments:
        name = seg.name.get_value()
        res = f"{seg.source_width}x{seg.source_height}"
        ref_combo.addItem(f"{name}  ({res})")
    ref_combo.setCurrentIndex(default_ref_idx)
    layout.addLayout(_field_row("Reference", ref_combo))

    # ── Detector selector ──
    det_combo = QComboBox()
    det_combo.addItems(["SIFT", "AKAZE", "SuperPoint"])
    det_combo.setCurrentIndex(0)
    layout.addLayout(_field_row("Detector", det_combo))

    # ── Mode selector ──
    mode_combo = QComboBox()
    mode_combo.addItems(["Similarity", "Affine", "Homography"])
    mode_combo.setCurrentIndex(0)
    layout.addLayout(_field_row("Mode", mode_combo))

    # ── Frame sampling ──
    frames_combo = QComboBox()
    frames_combo.addItems(["First Frame", "First + Last", "Every N Frames",
                           "Current Frame (Playhead)"])
    frames_combo.setCurrentIndex(0)
    layout.addLayout(_field_row("Frames", frames_combo))

    # ── Every N spinbox ──
    n_spin = QSpinBox()
    n_spin.setRange(1, 100)
    n_spin.setValue(5)
    n_spin.setEnabled(False)
    n_row = _field_row("Interval", n_spin)
    layout.addLayout(n_row)

    def _on_frames_changed(idx):
        n_spin.setEnabled(idx == 2)

    frames_combo.currentIndexChanged.connect(_on_frames_changed)

    # ── Min confidence: keyframes below this are dropped (and reported) ──
    conf_spin = QSpinBox()
    conf_spin.setRange(1, 100)
    conf_spin.setValue(30)
    conf_spin.setSuffix(" %")
    layout.addLayout(_field_row("Min Confidence", conf_spin))

    # ── Round to 0.5 checkbox ──
    from PySide6.QtWidgets import QCheckBox
    round_cb = QCheckBox("Round values to nearest 0.5")
    round_cb.setChecked(False)
    round_cb.setStyleSheet("QCheckBox { color: #ccc; font-size: 12px; }"
                           "QCheckBox::indicator { width: 14px; height: 14px; }")
    layout.addWidget(round_cb)

    # ── Separator ──
    sep2 = QFrame()
    sep2.setFrameShape(QFrame.HLine)
    sep2.setStyleSheet("color: #3a3f4f;")
    layout.addWidget(sep2)

    # ── Buttons ──
    btn_row = QHBoxLayout()
    btn_row.setSpacing(10)
    btn_row.addStretch()

    cancel_btn = QPushButton("Cancel")
    cancel_btn.setFixedWidth(90)
    cancel_btn.setStyleSheet(
        "QPushButton { background: #333; color: #ccc; border: 1px solid #555; "
        "  border-radius: 3px; padding: 6px 12px; font-size: 12px; }"
        "QPushButton:hover { background: #444; }"
    )
    cancel_btn.clicked.connect(dialog.reject)
    btn_row.addWidget(cancel_btn)

    align_btn = QPushButton("Align")
    align_btn.setFixedWidth(90)
    align_btn.setStyleSheet(
        "QPushButton { background: #E87E24; color: #fff; border: none; "
        "  border-radius: 3px; padding: 6px 12px; font-size: 12px; font-weight: bold; }"
        "QPushButton:hover { background: #f59035; }"
    )
    align_btn.clicked.connect(dialog.accept)
    align_btn.setDefault(True)
    btn_row.addWidget(align_btn)

    layout.addLayout(btn_row)

    # ── Execute ──
    if dialog.exec() != QDialog.Accepted:
        return None

    frames_map = {0: "first", 1: "first_last", 2: "every_n", 3: "playhead"}
    mode_map = {0: "similarity", 1: "affine", 2: "homography"}
    det_map  = {0: "sift", 1: "akaze", 2: "superpoint"}

    return {
        "ref_index":    ref_combo.currentIndex(),
        "detector":     det_map[det_combo.currentIndex()],
        "mode":         mode_map[mode_combo.currentIndex()],
        "solve_frames": frames_map[frames_combo.currentIndex()],
        "every_n":      n_spin.value() if frames_combo.currentIndex() == 2 else 1,
        "round_half":   round_cb.isChecked(),
        "min_confidence": conf_spin.value() / 100.0,
    }


# ---------------------------------------------------------------------------
# Per-segment alignment
# ---------------------------------------------------------------------------

def _align_single_segment(source_seg, ref_seg, ref_info, ref_base,
                          out_w, out_h, detector, mode, solve_frames, every_n,
                          ref_fps_ratio=1.0, ref_fps=23.976, round_half=False,
                          min_confidence=0.3):
    """Align a single source segment to the reference. Returns summary dict."""

    source_info = _get_segment_info(source_seg)
    source_name = source_seg.name.get_value()

    src_type = "container" if source_info.get("is_container") else "sequence"
    fps_info = f", fps={source_info['container_fps']:.3f}" if source_info.get("container_fps") else ""
    _log(f"Source: {source_info['width']}x{source_info['height']} "
         f"[{src_type}] @ {source_info['file_path']} "
         f"(frame_offset={source_info['frame_offset']}{fps_info}, "
         f"cs={source_info.get('colourspace', '?')})")

    # Camera raw formats: forge-io v0.3.0+ decodes ARRI (.ari/.arx) and RED (.r3d)
    # when the vendor backend env var is set. Other raw formats still need the
    # graded/comp version on another track.
    ext = os.path.splitext(source_info["file_path"])[1].lower()
    if ext in _UNSUPPORTED_RAW_EXTS:
        _log(f"Skipping {source_name}: camera raw format ({ext}) has no forge-io "
             f"decode path — use graded or comp version on another track")
        return f"Skipped (raw format {ext} — use graded/comp track)"
    if ext in _ARRI_EXTS or ext in _RED_EXTS:
        ok, reason = _raw_backend_available(ext)
        if not ok:
            _log(f"Skipping {source_name}: {reason}")
            return f"Skipped (raw {ext} — {reason})"
        if ext in _RED_EXTS:
            # forge-io v0.3.0 RED reader always decodes frame 0 of the clip; per-frame
            # selection is a future feature. Alignment math below still runs but
            # every sampled frame resolves to the same pixels.
            _log(f"Note: forge-io v0.3.0 R3D reader decodes clip frame 0 only — "
                 f"frame sampling will use the same image for every keyframe")

    rec_in = source_info["record_in_frame"]
    rec_out = source_info["record_out_frame"]
    seg_duration = rec_out - rec_in + 1

    # Check record range overlap with ref
    ref_rec_in = ref_info["record_in_frame"]
    ref_rec_out = ref_info["record_out_frame"]
    overlap_in = max(rec_in, ref_rec_in)
    overlap_out = min(rec_out, ref_rec_out)

    if overlap_in > overlap_out:
        _log(f"Skipping {source_name}: no record overlap with ref "
             f"(source {rec_in}-{rec_out}, ref {ref_rec_in}-{ref_rec_out})")
        return f"Skipped (no overlap with ref)"

    # Compute source frames (timewarp-aware)
    src_first = source_info["source_in_frame"]
    frame_offset = source_info["frame_offset"]
    tw = source_info.get("timewarp")

    def _source_frame_at_record(rec_frame):
        """Get on-disk source frame for a given record position, respecting timewarp.

        Flame timewarp API takes 1-based segment-relative frames and returns
        a source timing value — 1-based from the start of the full source clip
        including handles.  For a segment with head=19:
          get_timing(1) → 20.0  (edit point = head + 1)
        For a frame-based TW set to frame 39:
          get_timing(1) → 39.0

        On-disk:
          Sequences:  disk_frame = disk_first + (timing_val - 1)
          Containers: container_frame = timing_val - 1
        Unified:      disk_frame = src_first - head + (timing_val - 1) - frame_offset
        """
        if tw:
            # Convert absolute record frame to 1-based segment-relative
            seg_frame = float(rec_frame - rec_in + 1)
            tw_mode = tw.mode
            if tw_mode == "Timing":
                timing_val = tw.get_timing(seg_frame)
            else:
                # Speed mode (default)
                timing_val = tw.get_speed_timing(seg_frame)
            # timing_val is 1-based from source start (including handles).
            # src_first - frame_offset = disk_first + head (edit point on disk).
            # Subtract head to get disk_first, then add timing_val - 1.
            src_head = source_info["head"]
            # Truncate (floor) — Flame blends fractional frames, we want the primary source frame
            return int(src_first - src_head + (timing_val - 1.0) - frame_offset)
        else:
            flame_frame = src_first + (rec_frame - rec_in)
            return flame_frame - frame_offset

    def _ref_frame_at_record(rec_frame):
        """Get ref container frame for a given record position.

        Applies ref_fps_ratio to convert from timeline frame offset to
        container frame index when timeline fps ≠ ref container fps.
        """
        timeline_offset = rec_frame - ref_info["record_in_frame"]
        container_offset = int(round(timeline_offset * ref_fps_ratio))
        return ref_base + container_offset

    if tw:
        _log(f"Timewarp detected (mode={tw.mode})")

    # Build frame pairs — clamp to overlap region with ref
    if solve_frames == "first":
        sample_records = [overlap_in]
    elif solve_frames == "first_last":
        sample_records = [overlap_in, overlap_out]
    elif solve_frames == "every_n":
        sample_records = list(range(overlap_in, overlap_out + 1, every_n))
        # Always include last frame
        if sample_records[-1] != overlap_out:
            sample_records.append(overlap_out)
    elif solve_frames == "playhead":
        # Solve the single frame the timeline playhead is parked on. Lets the
        # artist pick the best frame (sharp, well-framed, features visible) by
        # parking on it, instead of a heuristic like "first frame".
        #
        # PyTime.frame is the absolute record frame — the same space as
        # record_in_frame (seg.record_in.frame), so it compares directly to the
        # source↔ref overlap. One frame → one transform → one Action keyframe:
        # ideal for static/locked shots, or a seed keyframe to refine on moves.
        import flame
        playhead = flame.timeline.clip.current_time.get_value().frame
        if playhead < overlap_in or playhead > overlap_out:
            _log(f"Skipping {source_name}: playhead {playhead} outside "
                 f"source↔ref overlap {overlap_in}-{overlap_out}")
            return "Skipped (playhead outside ref overlap)"
        _log(f"Playhead solve at record frame {playhead}")
        sample_records = [playhead]
    else:
        sample_records = [overlap_in]

    source_frames = [_source_frame_at_record(r) for r in sample_records]
    ref_frames = [_ref_frame_at_record(r) for r in sample_records]
    # Action keyframes: 1-based relative to segment start
    action_frames = [r - rec_in + 1 for r in sample_records]

    _log(f"Sample points: {len(source_frames)} frames")
    _log(f"  Source: {source_frames}")
    _log(f"  Ref: {ref_frames}")
    _log(f"  Action kf: {action_frames}")

    # Run CV solve
    solve_result = _run_cv_solve(
        source_info, ref_info,
        source_frames, ref_frames,
        out_w, out_h, detector, mode,
        action_frames[0], action_frames[-1],
        ref_fps=ref_fps,
    )

    if solve_result is None:
        _log(f"CV solve failed for {source_name}")
        return "No match"

    # Extract results
    if "frames" in solve_result:
        frame_results = solve_result["frames"]
    else:
        frame_results = [solve_result]

    for r in frame_results:
        _log(f"  kf {r.get('frame_index', 1)}: src {r.get('source_frame', '?')} "
             f"ref {r.get('ref_frame', '?')} "
             + ("FAILED (no match)" if r.get("failed")
                else f"conf={r['confidence']:.3f}"))
    if any(r.get("mirrored") for r in frame_results):
        _log("Mirror detected: plate is horizontally flipped vs ref "
             "(written as negative scaling/x)")

    kept, dropped = _partition_keyframes(frame_results, min_confidence)
    total = len(frame_results)
    for d in dropped:
        _log(f"Dropped {d}")
    if not kept:
        _log(f"Skipping {source_name}: no keyframe reached {min_confidence:.0%}")
        return f"Skipped: all {total} kf below {min_confidence:.0%} — " + "; ".join(dropped)

    kept_min = min(r["confidence"] for r in kept)
    _log(f"Keeping {len(kept)}/{total} kf, min confidence={kept_min:.3f}")

    # Build flame_values list
    flame_values_list = []
    for r in kept:
        flame_values_list.append({
            "frame_index": r.get("frame_index", 1),
            "position/x": r["position_x"],
            "position/y": r["position_y"],
            "rotation/z": r["rotation_z"],
            "scaling/x": r["scaling_x"],
            "scaling/y": r["scaling_y"],
            "shearing/x": r["shearing_x"],
        })

    # Round to nearest 0.5 if requested
    if round_half:
        _round_keys = ("position/x", "position/y", "rotation/z",
                       "scaling/x", "scaling/y", "shearing/x")
        for fv in flame_values_list:
            for k in _round_keys:
                fv[k] = round(fv[k] * 2.0) / 2.0

    # Apply Action effect — unique temp dir per segment to avoid stale data
    temp_dir = tempfile.mkdtemp(prefix="forge_cv_align_")

    try:
        _apply_action_effect(source_seg, flame_values_list, temp_dir)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)

    return {
        "keyframes": len(kept),
        "total": total,
        "dropped": dropped,
        "min_confidence": kept_min,
        "first_scale": kept[0]["scaling_x"],
        "mirrored": any(r.get("mirrored") for r in kept),
    }


def _partition_keyframes(frame_results, min_confidence):
    """Split solver keyframes into (kept, dropped-descriptions).

    A keyframe is kept when it solved (not ``failed``) and reached
    ``min_confidence``. Dropped ones are described for the artist, naming the
    first / last keyframe of the shot explicitly since cut points are where a
    solve most often breaks (blur, dissolves, neighbouring shot).
    """
    kept, dropped = [], []
    n = len(frame_results)
    for i, r in enumerate(frame_results):
        if not r.get("failed") and r["confidence"] >= min_confidence:
            kept.append(r)
            continue
        where = ("only " if n == 1 else "first " if i == 0
                 else "last " if i == n - 1 else "")
        why = "no match" if r.get("failed") else f"conf {r['confidence']:.0%}"
        dropped.append(f"{where}kf {r.get('frame_index', i + 1)} ({why})")
    return kept, dropped


# ---------------------------------------------------------------------------
# Segment info extraction
# ---------------------------------------------------------------------------

_CONTAINER_EXTS = frozenset(('.mov', '.mp4', '.m4v', '.mxf', '.avi', '.mkv'))

# ARRI / RED raw formats are decoded by forge-io v0.3.0+ via vendor backends
# (art-cmd for ARRI, REDline for RED). Availability is probed per-ext at
# runtime via _raw_backend_available().
_ARRI_EXTS = frozenset(('.ari', '.arx'))
_RED_EXTS = frozenset(('.r3d',))

# Camera raw formats with no decode path in forge-io. Skip with a message
# directing the user to the graded/comp version on another track.
_UNSUPPORTED_RAW_EXTS = frozenset(('.braw', '.dng', '.nef', '.cr2', '.cr3'))


def _raw_backend_available(ext):
    """Return (ok, reason) for whether forge-io can decode this raw ext.

    Checks both the live environment AND ~/.forge/config.yaml's red_backend /
    arri_backend keys, since the hook injects those into the cli_solve
    subprocess env regardless of how Flame was launched.
    """
    if ext in _ARRI_EXTS:
        if (os.environ.get("FORGE_ARRI_ART_PATH")
                or os.environ.get("FORGE_ARRI_SDK_PATH")
                or _FORGE_CONFIG.get("arri_backend")):
            return True, ""
        return False, "set arri_backend in ~/.forge/config.yaml (or FORGE_ARRI_ART_PATH) to enable ARRI decode"
    if ext in _RED_EXTS:
        if (os.environ.get("FORGE_RED_REDLINE_PATH")
                or os.environ.get("FORGE_RED_SDK_PATH")
                or _FORGE_CONFIG.get("red_backend")):
            return True, ""
        return False, "set red_backend in ~/.forge/config.yaml (or FORGE_RED_REDLINE_PATH) to enable RED decode"
    return False, f"no forge-io backend for {ext}"


def _first_disk_frame(file_path):
    """First on-disk frame number of a sequence path, or None.

    Flame <= 2027.1 returns the literal first frame (``plate.1001.exr``);
    2027.2+ returns the range (``plate.[1001-1010].exr``). Both mean the same
    thing — the range's left bound is the first frame on disk.
    """
    name = os.path.basename(file_path)
    m = re.search(r'\[(\d+)(?=[-,\]])', name)
    if m:
        return int(m.group(1))
    m = re.match(r'^(.*?)(\d+)(\.\w+)$', name)
    if m:
        return int(m.group(2))
    return None


def _get_segment_info(seg):
    """Extract media info from a segment."""
    timewarp = None
    for e in seg.effects:
        if e.type == "Timewarp":
            timewarp = e
            break

    file_path = str(seg.file_path)
    src_in = seg.source_in.frame
    ext = os.path.splitext(file_path)[1].lower()
    is_container = ext in _CONTAINER_EXTS

    try:
        head = int(seg.head)
    except (ValueError, TypeError, OverflowError):
        head = 0

    if is_container:
        # Container media (ProRes MOV, MXF, etc.)
        # head = handle frames before cut point in the container.
        # source_in maps to container frame = head.
        # frame_offset = source_in - head (so source_in - frame_offset = head = container frame)
        frame_offset = src_in - head

        # Probe container fps for accurate seek-based extraction
        container_fps = _probe_container_fps(file_path) or 23.976
    else:
        # Frame sequence (EXR, DPX, etc.)
        # file_path points to the first available media frame on disk.
        # head = number of handle frames before source_in.
        # frame_offset = source_in - (first_disk_frame + head)
        # Always compute from disk_first + head — the old os.path.exists
        # shortcut (frame_offset=0 when src_in matches a disk frame) breaks
        # timewarp calculations that depend on head being correct relative
        # to frame_offset.
        frame_offset = 0
        container_fps = 0.0
        disk_first = _first_disk_frame(file_path)
        if disk_first is not None:
            frame_offset = src_in - (disk_first + head)

    # Get colourspace from Flame
    try:
        colourspace = str(seg.get_colour_space())
    except Exception:
        colourspace = ""

    return {
        "file_path": file_path,
        "width": seg.source_width,
        "height": seg.source_height,
        "source_in_frame": seg.source_in.frame,
        "source_out_frame": seg.source_out.frame,
        "record_in_frame": seg.record_in.frame,
        "record_out_frame": seg.record_out.frame,
        "frame_offset": frame_offset,
        "head": head,
        "is_container": is_container,
        "container_fps": container_fps,
        "timewarp": timewarp,
        "colourspace": colourspace,
    }


def _compute_ref_base(ref_info):
    """Compute the on-disk frame for the ref's record_in (edit point).

    For containers: container frame = head (0-based from file start).
    For sequences:  disk frame = source_in - frame_offset (edit point on disk).
    """
    if ref_info["is_container"]:
        return ref_info["head"]
    else:
        return ref_info["source_in_frame"] - ref_info["frame_offset"]


def _parse_flame_fps(fps_str):
    """Parse Flame's frame_rate string to a float.

    Handles formats like "23.976 fps", "24 fps", "29.97 fps".
    Returns None on failure.
    """
    try:
        return float(fps_str.split()[0])
    except Exception:
        return None


def _probe_container_fps(path):
    """Return the frame rate of a video container via ffprobe, or None."""
    import subprocess
    ext = os.path.splitext(path)[1].lower()
    if ext not in (".mov", ".mp4", ".mxf", ".avi"):
        return None
    try:
        result = subprocess.run(
            [_resolve_bin("ffprobe"), "-v", "0", "-select_streams", "v:0",
             "-show_entries", "stream=r_frame_rate", "-of", "csv=p=0", path],
            capture_output=True, timeout=10,
        )
        text = result.stdout.decode("utf-8", errors="replace").strip().split("\n")[0]
        if "/" in text:
            num, den = text.split("/", 1)
            return float(num) / float(den)
        return float(text)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# CV solve
# ---------------------------------------------------------------------------

def _run_cv_solve(source_info, ref_info, source_frames, ref_frames,
                  out_w, out_h, detector, mode, record_in=1, record_out=1,
                  ref_fps=23.976):
    """Run the forge_cv alignment via subprocess."""
    import json
    import subprocess

    # Pass Flame's segment colourspace uniformly. forge-io v0.6.0's assume_source
    # is fill-unknown-only: a reader that declares an authoritative CS (raw →
    # ACES2065-1 / Linear REDWideGamutRGB, including ARRIRAW-in-MXF) wins and
    # Flame's log-encoded label is safely ignored; editorial containers / DPX that
    # declare `unknown` are filled from it. No per-format CS stripping needed.
    src_cs = source_info.get("colourspace", "")
    ref_cs = ref_info.get("colourspace", "")

    cmd = [
        _FORGE_PYTHON, "-m", "forge_cv.cli_solve",
        "--source", source_info["file_path"],
        "--source-frames", ",".join(str(f) for f in source_frames),
        "--ref", ref_info["file_path"],
        "--ref-frames", ",".join(str(f) for f in ref_frames),
        "--source-width", str(source_info["width"]),
        "--source-height", str(source_info["height"]),
        "--output-width", str(out_w),
        "--output-height", str(out_h),
        "--ref-width", str(ref_info["width"]),
        "--ref-height", str(ref_info["height"]),
        "--record-in", str(record_in),
        "--record-out", str(record_out),
        "--detector", detector,
        "--mode", mode,
        "--ref-fps", str(ref_fps),
        "--source-cs", src_cs,
        "--ref-cs", ref_cs,
    ]

    # Pass source container fps for seek-based extraction
    src_fps = source_info.get("container_fps", 0)
    if src_fps:
        cmd.extend(["--source-fps", str(src_fps)])

    _log(f"Subprocess: {' '.join(cmd)}")

    try:
        proc = subprocess.run(
            cmd, capture_output=True, timeout=120,
            env=_subprocess_env(),
        )
    except subprocess.TimeoutExpired:
        _log("CV solve subprocess timed out")
        return None

    stdout = proc.stdout.decode("utf-8", errors="replace")
    stderr = proc.stderr.decode("utf-8", errors="replace")

    if proc.returncode != 0:
        # "No match on any keyframe" still carries per-frame results: hand
        # them back so the summary can name which keyframes failed.
        try:
            failed = json.loads(stdout.strip())
        except (json.JSONDecodeError, ValueError):
            failed = None
        if isinstance(failed, dict) and failed.get("frames"):
            _log(f"CV solve: {failed.get('error', 'no match')}")
            return {"frames": failed["frames"]}
        _log(f"CV solve failed (exit {proc.returncode})")
        if stderr:
            _log(f"  stderr: {stderr[-500:]}")
        if stdout:
            _log(f"  stdout: {stdout[-500:]}")
        return None

    try:
        result = json.loads(stdout.strip())
    except json.JSONDecodeError:
        _log(f"CV solve returned invalid JSON: {stdout[:500]}")
        if stderr:
            _log(f"  stderr: {stderr[:500]}")
        return None

    if "error" in result:
        _log(f"CV solve error: {result['error']}")
        return None

    return result


# ---------------------------------------------------------------------------
# Action effect application (MUST run on main thread)
# ---------------------------------------------------------------------------

def _replace_action_effect(source_seg):
    """Give the segment exactly one fresh Action, replacing any existing ones.

    CV Align overwrites: the solve is the whole plate→ref transform, so any
    manual transform left on another axis of an old Action would stack on top
    of it (e.g. a hand-built mirror on axis2). Every existing Action is
    deleted and one default Action is created where the first one sat in the
    effect stack (or at Flame's default position if there was none).
    """
    import flame

    seg_name = source_seg.name.get_value()
    types = [e.type for e in source_seg.effects]
    after = ""
    if "Action" in types:
        i = types.index("Action")
        after = types[i - 1] if i > 0 else ""
        for e in [e for e in source_seg.effects if e.type == "Action"]:
            if not flame.delete(e, confirm=False):
                raise RuntimeError(f"Could not delete existing Action on {seg_name}")
        _log(f"Removed {types.count('Action')} existing Action effect(s) on {seg_name}")

    if after:
        try:
            source_seg.create_effect("Action", after)
        except TypeError:  # hosts without after_effect_type
            source_seg.create_effect("Action")
    else:
        source_seg.create_effect("Action")
    _log(f"Created Action effect on {seg_name}"
         + (f" (after {after})" if after else ""))

    for e in source_seg.effects:
        if e.type == "Action":
            return e
    return None


def _apply_action_effect(source_seg, flame_values_list, temp_dir):
    """Replace the segment's Action with a fresh one, inject CV keyframes, load back."""
    import json
    import subprocess

    efx = _replace_action_effect(source_seg)

    if efx is None:
        raise RuntimeError("Action effect not found after creation")

    # Save baseline setup
    setup_base = os.path.join(temp_dir, "cv_align")
    efx.save_setup(setup_base)
    _log(f"Saved baseline to {setup_base}")

    # save_setup creates either flat file or bundle directory
    action_path = setup_base + ".action"
    if os.path.isdir(action_path):
        action_file = os.path.join(action_path, "_action.action")
    else:
        action_file = action_path

    if not os.path.exists(action_file):
        raise RuntimeError(f"save_setup did not create action file at {action_file}")

    # Log baseline axis1 values
    try:
        with open(action_file) as _af:
            baseline_text = _af.read()
        import re as _re
        for ch_name in ("position/x", "position/y", "scaling/x", "scaling/y"):
            m = _re.search(
                r'Channel\s+' + _re.escape(ch_name) + r'.*?Value\s+([\d\.\-e]+)',
                baseline_text, _re.DOTALL)
            val = m.group(1) if m else "?"
            _log(f"  baseline {ch_name} = {val}")
    except Exception as _e:
        _log(f"  (could not read baseline: {_e})")

    # Build transforms list for subprocess
    transforms_data = []
    for fv in flame_values_list:
        _log(f"  injecting: pos=({fv['position/x']:.2f}, {fv['position/y']:.2f}) "
             f"scale=({fv['scaling/x']:.2f}, {fv['scaling/y']:.2f}) "
             f"rot={fv['rotation/z']:.4f}")
        transforms_data.append({
            "frame_index": fv.get("frame_index", 1),
            "position_x": fv["position/x"],
            "position_y": fv["position/y"],
            "rotation_z": fv["rotation/z"],
            "scaling_x": fv["scaling/x"],
            "scaling_y": fv["scaling/y"],
            "shearing_x": fv.get("shearing/x", 0.0),
        })

    inject_script = (
        "import json, sys\n"
        "from forge_cv.action_writer import inject_transforms\n"
        "from forge_cv.types import AffineTransform\n"
        "data = json.loads(sys.argv[1])\n"
        "transforms = []\n"
        "for fv in data:\n"
        "    transforms.append(AffineTransform(\n"
        "        frame_index=fv['frame_index'],\n"
        "        tx=fv['position_x'], ty=-fv['position_y'],\n"
        "        rotation=fv['rotation_z'],\n"
        "        scale_x=fv['scaling_x']/100, scale_y=fv['scaling_y']/100,\n"
        "        shear=fv.get('shearing_x', 0), confidence=1.0))\n"
        "with open(sys.argv[2]) as f:\n"
        "    original = f.read()\n"
        "modified = inject_transforms(original, transforms)\n"
        "with open(sys.argv[2], 'w') as f:\n"
        "    f.write(modified)\n"
        "print('OK')\n"
    )

    _log(f"Injecting {len(transforms_data)} keyframe(s) into: {action_file}")
    proc = subprocess.run(
        [_FORGE_PYTHON, "-c", inject_script, json.dumps(transforms_data), action_file],
        capture_output=True, timeout=30,
    )

    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace")
        raise RuntimeError(f"Action injection failed: {err[-500:]}")

    _log("Injected CV keyframes into .action file")

    # Load modified setup back
    efx.load_setup(setup_base)
    _log("Loaded modified setup back onto effect")
