"""Everything stored about one analysed frame (``multivision_db.FrameRecords``: every table,
the database file, the query, the rows), plus what the manager computes for it and does not
store: the ballet evaluation of the frame (from its keypoints) and the movement of each limb.
"""

from __future__ import annotations

from multivision_db import AnalysisStore, Frame, FrameRecords, Section

from app.ballet.evaluation import evaluate_pose
from app.ballet.limb_motion import DEFAULT_THRESHOLD, analyse_limbs


def _movement_at(movements: list[dict], limb: str, time: float) -> str | None:
    """The limb's movement going on at ``time``: its span and the step recognised, if any."""
    for movement in movements:
        if movement["limb"] == limb and movement["start"] <= time <= movement["end"]:
            name = f" · {movement['movement']}" if movement.get("movement") else ""
            return f"{movement['start']:.2f}–{movement['end']:.2f} s, peak {movement['peak']}{name}"
    return None


def _as_analysed(frame: Frame) -> dict:
    return {"source_time": frame.source_time, "dancer": {"keypoints": frame.keypoints} if frame.keypoints else None}


def computed_sections(fps: float):
    def sections(frame: Frame | None, frames: list[Frame]) -> list[Section]:
        evaluation = Section("computed", "evaluation", "the pose read from this frame's keypoints: angles, step "
                             "candidates, feedback, body parts", "evaluate_pose(frames.keypoints)")  # fmt: skip
        limbs = Section("computed", "limb movement", "each limb's speed at this frame (torso lengths per second)",
                        f"from the frames' keypoints, threshold {DEFAULT_THRESHOLD}")  # fmt: skip
        if frame is None:
            return [evaluation, limbs]
        if frame.keypoints:
            evaluation.rows.append(evaluate_pose(frame.keypoints).to_api())
        analysis = {"fps": fps, "frames": [_as_analysed(f) for f in frames]}
        found = analyse_limbs(analysis, DEFAULT_THRESHOLD)
        position = next(i for i, f in enumerate(frames) if f.frame == frame.frame)
        for limb in found["limbs"]:
            speed = found["speeds"][limb["id"]][position]
            limbs.rows.append({
                "limb": limb["id"], "label": limb["label"], "speed": speed,
                "moving": speed is not None and speed >= DEFAULT_THRESHOLD,
                "in_movement": _movement_at(found["movements"], limb["id"], frame.source_time),
            })  # fmt: skip
        return [evaluation, limbs]

    return sections


def frame_record(records: FrameRecords, analyses: AnalysisStore, video_id: str, seconds: float) -> dict:
    """The analysed frame nearest to ``seconds``, as the databases hold it, with what is computed."""
    analysis = analyses.get(video_id)
    return records.frame_record(video_id, seconds, computed_sections((analysis.fps if analysis else None) or 15.0))
