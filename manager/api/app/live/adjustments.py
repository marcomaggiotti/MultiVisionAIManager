"""Keypoint adjustments: the user's corrected position of a dancer's keypoints at one
moment of a video (or in one picture).

They are stored per media (``media_key``: a file's name and size) and per time inside
it (``source_time``, seconds; 0 for a picture). When the same media is analysed again,
a frame close enough to an adjusted moment uses the adjusted keypoints instead of the
model's, so recognition, counting and feedback follow the correction. The record and its
table (``keypoint_adjustments``) belong to the data layer (``multivision_db``).
"""

from __future__ import annotations

from dataclasses import replace

from multivision_db import KeypointAdjustment

from app.ballet.keypoints import VISIBILITY_THRESHOLD, Keypoint

__all__ = ["KeypointAdjustment", "box_around", "find_adjustment", "match_tolerance"]

# Frames of a replayed video are not sampled at exactly the same times: an adjustment
# applies to a frame within half the gap between frames (so to the closest one), at
# least this distance and at most MAX_MATCH_TOLERANCE_SECONDS.
MATCH_TOLERANCE_SECONDS = 0.05
MAX_MATCH_TOLERANCE_SECONDS = 0.25
BOX_PADDING = 0.08  # share of the keypoints' extent added around them
KEYPOINT_COUNT = len(Keypoint)


def box_around(keypoints: list[list[float]]) -> dict:
    """A box around the visible keypoints (all of them if none is visible)."""
    visible = [point for point in keypoints if point[2] >= VISIBILITY_THRESHOLD] or keypoints
    xs, ys = [point[0] for point in visible], [point[1] for point in visible]
    pad_x = (max(xs) - min(xs)) * BOX_PADDING
    pad_y = (max(ys) - min(ys)) * BOX_PADDING
    return {
        "x1": round(max(0.0, min(xs) - pad_x), 1),
        "y1": round(max(0.0, min(ys) - pad_y), 1),
        "x2": round(max(xs) + pad_x, 1),
        "y2": round(max(ys) + pad_y, 1),
    }


def match_tolerance(frame_gap: float | None) -> float:
    """How far from a saved moment a frame may be, given the time since the previous frame."""
    if not frame_gap or frame_gap <= 0:
        return MATCH_TOLERANCE_SECONDS
    return min(MAX_MATCH_TOLERANCE_SECONDS, max(MATCH_TOLERANCE_SECONDS, frame_gap / 2))


def find_adjustment(
    adjustments: list[KeypointAdjustment], source_time: float | None, tolerance: float = MATCH_TOLERANCE_SECONDS
) -> KeypointAdjustment | None:
    """The adjustment closest to ``source_time``, if within ``tolerance``."""
    if source_time is None or not adjustments:
        return None
    closest = min(adjustments, key=lambda adjustment: abs(adjustment.source_time - source_time))
    return closest if abs(closest.source_time - source_time) <= tolerance else None


def shift_adjustments(
    adjustments: list[KeypointAdjustment], media_key: str, start: float, end: float
) -> list[KeypointAdjustment]:
    """The adjustments between ``start`` and ``end`` for the part cut out as ``media_key``
    (its time 0 is the source's ``start``)."""
    return [
        replace(adjustment, media_key=media_key, source_time=round(adjustment.source_time - start, 3))
        for adjustment in adjustments
        if start <= adjustment.source_time <= end
    ]
