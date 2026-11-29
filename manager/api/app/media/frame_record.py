"""Everything stored about one analysed frame (``multivision_db.FrameRecords``: every table,
the database file, the query, the rows), plus what the manager computes for it: the movement
of each limb at the frame, from the analysis (not stored, and marked so).
"""

from __future__ import annotations

from multivision_db import FrameRecords, Section

from app.ballet.limb_motion import DEFAULT_THRESHOLD, analyse_limbs


def _movement_at(movements: list[dict], limb: str, time: float) -> str | None:
    """The limb's movement going on at ``time``: its span and the step recognised, if any."""
    for movement in movements:
        if movement["limb"] == limb and movement["start"] <= time <= movement["end"]:
            name = f" · {movement['movement']}" if movement.get("movement") else ""
            return f"{movement['start']:.2f}–{movement['end']:.2f} s, peak {movement['peak']}{name}"
    return None


def limb_movement(analysis: dict | None, position: int | None, time: float) -> list[Section]:
    """Each limb's speed at the frame and whether it counts as moving."""
    section = Section("computed", "limb movement", "each limb's speed at this frame (torso lengths per second)",
                      f"from the analysis document, at {time:.3f} s, threshold {DEFAULT_THRESHOLD}")  # fmt: skip
    if analysis and position is not None:
        limbs = analyse_limbs(analysis, DEFAULT_THRESHOLD)
        for limb in limbs["limbs"]:
            speed = limbs["speeds"][limb["id"]][position]
            section.rows.append({
                "limb": limb["id"], "label": limb["label"], "speed": speed,
                "moving": speed is not None and speed >= DEFAULT_THRESHOLD,
                "in_movement": _movement_at(limbs["movements"], limb["id"], time),
            })  # fmt: skip
    return [section]


def frame_record(records: FrameRecords, video_id: str, seconds: float) -> dict:
    """The analysed frame nearest to ``seconds``, as the databases hold it, with the limbs' movement."""
    return records.frame_record(video_id, seconds, limb_movement)
