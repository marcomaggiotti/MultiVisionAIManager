"""Analyse library videos in the manager, once, when they are added.

Every frame of the video (at ``fps``, at most ``MAX_FRAMES``) goes through the same
pipeline as the live studio (YOLO pose → main dancer → smoothing → ballet evaluation →
movements and corrections), in video time. What it finds is stored once, in the data
layer's tables (``multivision_db.AnalysisStore``):

    analysis     how the video is analysed (run, fps, picture size, model, settings), its state
    frames       each frame: time, people, the dancer's box and keypoints, motion
    movements    the steps recognised; comments: the corrections said
    pictures     each frame's picture (the media store: a database now, Azure later)

What can be computed from these is computed when read (``document``): the ballet
evaluation of each frame (from its keypoints), the step held at each frame and the counts
(from the movements). The live studio only loads and plays this: it analyses nothing.
Videos are analysed one at a time, in the order they were added; the state survives a
restart, and an interrupted analysis starts again. Keypoints corrected by hand are the
frames' own (YOLO's kept beside them) and carry over to a new analysis of the video.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import asdict, dataclass
from pathlib import Path

from multivision_db import (
    Analysis,
    AnalysisResult,
    AnalysisStore,
    Comment,
    Frame,
    HistoryStore,
    KeypointAdjustment,
    MediaStore,
    Movement,
)
from multivision_db.analysis import DONE, FAILED, QUEUED, RUNNING
from multivision_db.media import FRAME

from app.ballet.evaluation import evaluate_pose
from app.live.adjustments import box_around
from app.live.session import LiveSession, LiveSettings
from app.media import ffmpeg
from app.media.library import LibraryVideo, VideoLibrary

logger = logging.getLogger(__name__)

MAX_FRAMES = 1500  # a long video is sampled more sparsely
MAX_SIDE = 640  # analysed pictures, like the live studio's default resolution
JPEG_QUALITY = 3  # ffmpeg's mjpeg scale: 2 (best) to 31
READ_CHUNK = 1 << 16
JPEG_START, JPEG_END = b"\xff\xd8", b"\xff\xd9"
PROGRESS_EVERY = 5  # frames between two progress updates in the database
MADE_FROM_ANALYSES = ("comparison", "annotated")  # library videos drawn from analyses: nothing to analyse

# One frame through YOLO and the session: (jpeg, session, video time) -> the frame's result.
FrameAnalyser = Callable[[bytes, LiveSession, float, float], Awaitable[dict]]


@dataclass
class AnalysisSettings:
    fps: float = 15.0  # analysed frames per second of video
    detection_confidence: float = 0.3
    confidence: float = 0.35  # minimum score to recognise a movement
    hold: int = 4
    smoothing: float = 0.5

    @classmethod
    def of(cls, analysis: Analysis | None) -> AnalysisSettings:
        if analysis is None:
            return cls()
        defaults = cls()
        return cls(**{name: getattr(analysis, name) if getattr(analysis, name) is not None else value
                      for name, value in asdict(defaults).items()})  # fmt: skip


def state_api(analysis: Analysis, frames: int) -> dict:
    """An analysis' state as the API gives it (``frames``: how many are stored)."""
    return {
        "status": analysis.status,
        "progress": round(analysis.progress, 3),
        "frames": frames,
        "error": analysis.error,
        "settings": asdict(AnalysisSettings.of(analysis)),
        "updated": analysis.finished or analysis.started,
    }


def frame_rate(duration: float, wanted_fps: float) -> float:
    """The analysed frame rate: ``wanted_fps``, lower for videos that would exceed MAX_FRAMES."""
    return min(wanted_fps, MAX_FRAMES / max(duration, 1e-6))


def scaled_size(width: int, height: int, max_side: int = MAX_SIDE) -> tuple[int, int]:
    """At most ``max_side`` on the longer side, even numbers (what video encoders want)."""
    scale = min(1.0, max_side / max(width, height))
    return max(2, round(width * scale / 2) * 2), max(2, round(height * scale / 2) * 2)


def split_jpegs(buffer: bytearray) -> list[bytes]:
    """Take the complete JPEGs off the front of ``buffer`` (an ffmpeg mjpeg stream)."""
    pictures = []
    while True:
        start = buffer.find(JPEG_START)
        end = buffer.find(JPEG_END, start + 2) if start >= 0 else -1
        if end < 0:
            return pictures
        pictures.append(bytes(buffer[start : end + 2]))
        del buffer[: end + 2]


async def video_frames(path: Path, fps: float, size: tuple[int, int]) -> AsyncIterator[bytes]:
    """The video's pictures at ``fps``, as JPEGs, from one ffmpeg process (no seeking)."""
    ffmpeg.require_ffmpeg()
    process = await asyncio.create_subprocess_exec(
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(path),
        "-vf", f"fps={fps:.6f},scale={size[0]}:{size[1]}", "-an",
        "-f", "image2pipe", "-c:v", "mjpeg", "-q:v", str(JPEG_QUALITY), "-",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )  # fmt: skip
    buffer = bytearray()
    try:
        while chunk := await process.stdout.read(READ_CHUNK):
            buffer.extend(chunk)
            for picture in split_jpegs(buffer):
                yield picture
        errors = await process.stderr.read()
        if await process.wait() != 0:
            raise ffmpeg.VideoError(f"ffmpeg could not read this video: {errors.decode(errors='replace')[-300:]}")
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


class VideoAnalyses:
    def __init__(
        self,
        analyses: AnalysisStore,
        media: MediaStore,
        library: VideoLibrary,
        store: HistoryStore,
        analyse_frame: FrameAnalyser,
    ) -> None:
        self.analyses = analyses
        self.media = media
        self.library = library
        self.store = store  # keypoint adjustments of media not analysed yet (a video just cut)
        self.analyse_frame = analyse_frame
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._lock = threading.Lock()

    # --- state ----------------------------------------------------------------------
    def state(self, video_id: str) -> Analysis | None:
        return self.analyses.get(video_id)

    def states(self) -> dict[str, Analysis]:
        return self.analyses.all()

    # --- queue ----------------------------------------------------------------------
    def enqueue(self, video_id: str, settings: AnalysisSettings | None = None) -> Analysis:
        """Analyse the video (again) as soon as the earlier ones are done."""
        previous = self.analyses.get(video_id)
        chosen = settings or AnalysisSettings.of(previous)
        analysis = Analysis(video_id, previous.run if previous else _new_run(), QUEUED, **asdict(chosen))
        if previous:  # until the new analysis is done, the frames shown are the previous one's
            analysis.width, analysis.height, analysis.model = previous.width, previous.height, previous.model
        self.analyses.save(analysis)
        self._queue.put_nowait(video_id)
        return analysis

    def resume(self) -> int:
        """At start: analyse the videos never analysed, and those interrupted by a restart."""
        states = self.states()
        waiting = [
            video.id
            for video in sorted(self.library.list(), key=lambda video: video.created)
            if video.source not in MADE_FROM_ANALYSES
            and (video.id not in states or states[video.id].status in (QUEUED, RUNNING))
        ]
        for video_id in waiting:
            self.enqueue(video_id)
        return len(waiting)

    def forget(self, video_id: str) -> None:
        """The video was deleted: its analysis goes too (its pictures go with the video)."""
        self.analyses.delete(video_id)
        self.media.delete_pictures(video_id, FRAME)

    async def run_forever(self) -> None:
        while True:
            video_id = await self._queue.get()
            analysis = self.analyses.get(video_id)
            if analysis is None or analysis.status != QUEUED:
                continue  # deleted, or already analysed by an earlier entry of the queue
            try:
                video = self.library.get(video_id)
            except LookupError:
                self.forget(video_id)
                continue
            try:
                await self.analyse(video, analysis)
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 - any failure is shown on the video
                logger.exception("analysis of %s failed", video_id)
                analysis.status, analysis.error = FAILED, f"{type(error).__name__}: {error}"
                self.analyses.save(analysis)

    # --- the analysis itself ------------------------------------------------------------
    async def analyse(self, video: LibraryVideo, analysis: Analysis) -> None:
        settings = AnalysisSettings.of(analysis)
        fps = frame_rate(video.duration, settings.fps)
        size = scaled_size(video.width, video.height)
        expected = max(1, int(video.duration * fps))
        # the corrections by hand: the previous analysis' frames', and those waiting for this media
        previous = {round(frame.source_time, 3): frame for frame in self.analyses.corrected(video.id)}
        waiting = self.store.list_adjustments(video.media_key)
        session = LiveSession(LiveSettings(settings.smoothing, settings.hold, settings.confidence))
        session.use_media(video.media_key, [*self._as_adjustments(video, list(previous.values()), analysis), *waiting])
        analysis.run, analysis.status, analysis.progress, analysis.error = _new_run(), RUNNING, 0.0, None
        analysis.fps, (analysis.width, analysis.height) = round(fps, 4), size
        analysis.started, analysis.finished = time.time(), None
        self.analyses.save(analysis)
        self.media.delete_pictures(video.id, FRAME)

        frames: list[Frame] = []
        async for picture in video_frames(self.library.file_path(video.id), fps, size):
            index = len(frames)
            source_time = round(index / fps, 3)
            result = await self.analyse_frame(picture, session, source_time, settings.detection_confidence)
            self.media.put_picture(video.id, FRAME, index, picture)
            frames.append(self._frame(index, source_time, result, previous))
            analysis.model = analysis.model or result.get("model")
            if index % PROGRESS_EVERY == 0:
                self.analyses.set_progress(video.id, min(0.99, (index + 1) / expected))
        if not frames:
            raise ffmpeg.VideoError("no picture could be read from this video")
        summary = session.summary(now=frames[-1].source_time)  # the movement held at the end is closed too
        movements = [Movement(e["start"], e["end"], e["step"], e.get("best_score")) for e in summary["events"]]
        comments = [Comment(c["t"], c.get("part") or "", c.get("status"), c.get("message"), c.get("value"),
                            c.get("target")) for c in session.correction_log.comments]  # fmt: skip
        with self._lock:
            self.analyses.replace_result(video.id, AnalysisResult(frames, movements, comments))
            analysis.status, analysis.progress, analysis.finished = DONE, 1.0, time.time()
            self.analyses.save(analysis)
        for adjustment in waiting:  # now the frames' own
            self.store.delete_adjustment(adjustment.media_key, adjustment.source_time)
        logger.info("analysed %s: %d frames", video.name, len(frames))

    @staticmethod
    def _frame(index: int, source_time: float, result: dict, previous: dict[float, Frame]) -> Frame:
        dancer = result.get("dancer") or {}
        detected = None
        if result.get("adjusted"):  # corrected by hand: YOLO's keypoints are kept beside
            earlier = previous.get(round(source_time, 3))
            detected = result.get("detected_keypoints") or (earlier.detected_keypoints if earlier else None) or []
        return Frame(index, source_time, result.get("people") or 0, dancer.get("confidence"), dancer.get("box"),
                     dancer.get("keypoints"), detected, result.get("motion"))  # fmt: skip

    @staticmethod
    def _as_adjustments(video: LibraryVideo, frames: list[Frame], analysis: Analysis) -> list[KeypointAdjustment]:
        image = {"width": analysis.width, "height": analysis.height} if analysis.width else None
        return [
            KeypointAdjustment(video.media_key, frame.source_time, frame.keypoints, box_around(frame.keypoints), image)
            for frame in frames
            if frame.keypoints
        ]

    # --- reading ------------------------------------------------------------------------
    def frame_picture(self, video_id: str, index: int) -> bytes | None:
        return self.media.picture(video_id, FRAME, index)

    def document(self, video_id: str, evaluations: bool = True) -> dict | None:
        """The video's analysis as the studio plays it (None until one is done): each frame with
        its dancer, its evaluation (computed from the keypoints), the step held, the movements
        ended and the comments said at it, the counts so far; the movements; the comments."""
        analysis = self.analyses.get(video_id)
        if analysis is None or analysis.status != DONE:
            return None
        video = self.library.get(video_id)
        frames = self.analyses.frames(video_id)
        movements = self.analyses.movements(video_id)
        comments = self.analyses.comments(video_id)
        events = [{"step": m.step, "start": m.start, "end": m.end, "best_score": m.score} for m in movements]
        said = [_comment_api(comment, movements) for comment in comments]
        image = {"width": analysis.width, "height": analysis.height}
        results, counts, ended, spoken = [], {}, 0, 0
        for frame in frames:
            new_events = []
            while ended < len(events) and events[ended]["end"] <= frame.source_time:
                new_events.append(events[ended])
                counts[events[ended]["step"]] = counts.get(events[ended]["step"], 0) + 1
                ended += 1
            new_comments = []
            while spoken < len(said) and said[spoken]["t"] <= frame.source_time:
                new_comments.append(said[spoken])
                spoken += 1
            held = next((m for m in movements if m.start <= frame.source_time <= m.end), None)
            results.append({
                "index": frame.frame, "frame": frame.frame + 1, "t": frame.source_time,
                "source_time": frame.source_time,
                "people": frame.people, "image": image, "motion": frame.motion, "adjusted": frame.corrected,
                "dancer": {"box": frame.box, "confidence": frame.confidence, "keypoints": frame.keypoints}
                if frame.keypoints else None,
                "evaluation": evaluate_pose(frame.keypoints).to_api() if evaluations and frame.keypoints else None,
                "current": {"step": held.step if held else None, "since": held.start if held else None,
                            "held_s": round(frame.source_time - held.start, 2) if held else None},
                "counts": dict(counts), "new_events": new_events, "new_comments": new_comments, "model": analysis.model,
            })  # fmt: skip
        return {
            "video_id": video.id, "media_key": video.media_key, "name": video.name, "fps": analysis.fps,
            "run": analysis.run, "settings": analysis.settings, "size": image, "analysed": analysis.finished,
            "frames": results, "events": events, "comments": said, "counts": counts,
        }  # fmt: skip

    # --- keypoints corrected by hand ----------------------------------------------------
    def _analysed_video(self, media_key: str) -> LibraryVideo | None:
        return next((video for video in self.library.list() if video.media_key == media_key
                     and self.analyses.get(video.id) is not None), None)  # fmt: skip

    def correct(self, media_key: str, source_time: float, keypoints: list[list[float]] | None) -> bool:
        """Correct (or, with ``None``, restore) the analysed frame of that moment of the library
        video with this media key. False when no analysed library video has that frame."""
        video = self._analysed_video(media_key)
        if video is None:
            return False
        analysis = self.analyses.get(video.id)
        frame = self.analyses.frame_near(video.id, source_time, 0.5 / max(analysis.fps or 15.0, 1e-6))
        if frame is None:
            return False
        with self._lock:
            if keypoints is None:
                self.analyses.restore(video.id, frame.frame)
            else:
                self.analyses.correct(video.id, frame.frame, keypoints)
        return True

    def corrections(self, media_key: str) -> list[KeypointAdjustment]:
        """Every correction by hand of this media: an analysed library video's frames', and those
        waiting in the adjustments (a picture, a video not analysed yet)."""
        video = self._analysed_video(media_key)
        found = list(self.store.list_adjustments(media_key))
        if video is not None:
            found += self._as_adjustments(video, self.analyses.corrected(video.id), self.analyses.get(video.id))
        return sorted(found, key=lambda adjustment: adjustment.source_time)


def _new_run() -> str:
    return uuid.uuid4().hex[:16]


def _comment_api(comment: Comment, movements: list[Movement]) -> dict:
    held = next((m.step for m in movements if m.start <= comment.source_time <= m.end), None)
    return {"t": comment.source_time, "pose": held, "part": comment.part, "status": comment.status,
            "message": comment.message, "value": comment.value, "target": comment.target}  # fmt: skip
