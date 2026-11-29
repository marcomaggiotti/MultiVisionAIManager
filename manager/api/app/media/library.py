"""The video library: videos uploaded (or cut, or made) once, then chosen anywhere in the app.

The records and files are kept by the data layer (``multivision_db.VideoStore``: the
``videos`` table and the ``videos/`` folder); adding a video here reads it with ffmpeg first
(its duration, size and a thumbnail), so only readable videos get in.
"""

from __future__ import annotations

import shutil
import time
from pathlib import Path

from multivision_db import LibraryVideo, VideoStore

from app.media import ffmpeg

__all__ = ["LibraryVideo", "VideoLibrary"]

THUMBNAIL_MAX_SIDE = 360
THUMBNAIL_AT_SHARE = 0.1  # of the duration (the very first frame is often black)


class VideoLibrary(VideoStore):
    async def add(self, source: Path, name: str, origin: str = "upload", parent_id: str | None = None) -> LibraryVideo:
        """Move the video at ``source`` into the library (it must be a readable video)."""
        video_id, target = self.reserve(name)
        shutil.move(source, target)
        try:
            info = await ffmpeg.probe(target)
            thumbnail = await ffmpeg.frame_at(target, info.duration * THUMBNAIL_AT_SHARE, THUMBNAIL_MAX_SIDE)
        except ffmpeg.VideoError:
            target.unlink(missing_ok=True)
            raise
        video = LibraryVideo(
            id=video_id,
            name=Path(name).name,
            file=target.name,
            size=target.stat().st_size,
            duration=info.duration,
            width=info.width,
            height=info.height,
            created=time.time(),
            source=origin,
            parent_id=parent_id,
            notes="",
        )
        return self.insert(video, thumbnail)
