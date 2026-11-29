"""Real-time studio: frames over a WebSocket (or HTTP), and saved sessions."""

from __future__ import annotations

import json
from typing import Annotated

import httpx
from fastapi import APIRouter, Body, File, HTTPException, Request, Response, UploadFile, WebSocket, WebSocketDisconnect

from app.api.dependencies import HttpClient, Registry, Store, running_yolo_url
from app.ballet.evaluation import evaluate_pose
from app.http_errors import describe_http_error
from app.live import LiveSession, process_frame
from app.modules import ModuleRegistry

DERIVED = ("angles", "parts", "pose", "held")  # a session frame's: computed when read (keypoints, events)
router = APIRouter(tags=["live"])
DEFAULT_DETECTION_CONFIDENCE = 0.3


def _live_sessions(app) -> dict[str, LiveSession]:
    return app.state.live_sessions


@router.websocket("/api/live/ws")
async def live_websocket(websocket: WebSocket) -> None:
    """One real-time session.

    Binary message = one JPEG frame, answered by one ``{"type": "frame", ...}`` message.
    Text messages:

    * ``{"type": "media", "media_key"}``: the video (or pictures) being analysed; loads its
      saved keypoint adjustments;
    * ``{"type": "frame", "source_time"}``: the time inside the video of the next frame;
    * ``{"type": "config", "smoothing", "hold", "confidence", "detection_confidence"}``;
    * ``{"type": "summary"}``.
    """
    await websocket.accept()
    app = websocket.app
    registry: ModuleRegistry = app.state.registry
    client: httpx.AsyncClient = app.state.http_client
    session = LiveSession()
    _live_sessions(app)[session.id] = session
    detection_confidence = DEFAULT_DETECTION_CONFIDENCE
    next_frame_source_time: float | None = None
    await websocket.send_json({"type": "hello", "session": session.id})
    if problem := await registry.ensure_running("yolo"):
        await websocket.send_json({"type": "error", "message": f"YOLO module: {problem}"})
    try:
        while True:
            message = await websocket.receive()
            if message.get("type") == "websocket.disconnect":
                break
            if message.get("bytes") is not None:
                try:
                    result = await process_frame(
                        client,
                        await running_yolo_url(registry),
                        session,
                        message["bytes"],
                        detection_confidence,
                        source_time=next_frame_source_time,
                    )
                    await websocket.send_json({"type": "frame", **result})
                except (httpx.HTTPError, RuntimeError, ValueError) as error:
                    await websocket.send_json({"type": "error", "message": describe_http_error(error)})
                continue
            command = json.loads(message.get("text") or "{}")
            if command.get("type") == "frame":
                next_frame_source_time = command.get("source_time")
            elif command.get("type") == "media":
                media_key = command.get("media_key")
                adjustments = websocket.app.state.video_analyses.corrections(media_key) if media_key else []
                session.use_media(media_key, adjustments)
                await websocket.send_json(
                    {"type": "media", "media_key": media_key, "adjustments": [a.source_time for a in adjustments]}
                )
            elif command.get("type") == "config":
                session.configure(command.get("smoothing"), command.get("hold"), command.get("confidence"))
                detection_confidence = float(command.get("detection_confidence") or detection_confidence)
                await websocket.send_json(
                    {"type": "config", **vars(session.settings), "detection_confidence": detection_confidence}
                )
            elif command.get("type") == "summary":
                await websocket.send_json({"type": "summary", **session.summary()})
    except WebSocketDisconnect:
        pass
    finally:
        _live_sessions(app).pop(session.id, None)


@router.post("/api/live/frame")
async def live_frame(
    request: Request,
    registry: Registry,
    client: HttpClient,
    image: Annotated[UploadFile, File()],
    session_id: str | None = None,
) -> dict:
    """HTTP version of the WebSocket: one frame per call, in an existing or new session."""
    sessions = _live_sessions(request.app)
    session = sessions.get(session_id) if session_id else None
    if session is None:
        session = LiveSession()
        sessions[session.id] = session
    try:
        result = await process_frame(client, await running_yolo_url(registry), session, await image.read())
    except RuntimeError as error:
        raise HTTPException(503, str(error)) from error
    except httpx.HTTPError as error:
        raise HTTPException(502, describe_http_error(error)) from error
    return {"session": session.id, **result}


@router.post("/api/live/sessions")
def save_session(session: Annotated[dict, Body()], store: Store) -> dict:
    """Keep a camera session. Each frame's angles, body parts, pose and step held are not stored:
    they are computed (from its keypoints, from the events) when the session is read."""
    for point in session.get("series") or []:
        for derived in DERIVED:
            point.pop(derived, None)
    return {"id": store.save_session(session, session.get("title"))}


@router.get("/api/live/sessions")
def list_sessions(store: Store, limit: int = 50) -> list[dict]:
    return store.list_sessions(limit)


@router.get("/api/live/sessions/{session_id}")
def get_session(session_id: str, store: Store) -> dict:
    session = store.get_session(session_id)
    events = session.get("events") or []
    for point in session.get("series") or []:
        t = point.get("t") or 0
        point["held"] = next((e["step"] for e in events if e["start"] <= t <= e["end"]), None)
        if point.get("keypoints"):
            evaluation = evaluate_pose(point["keypoints"]).to_api()
            point.update(angles=evaluation["angles"], parts=evaluation["parts"],
                         pose=(evaluation.get("pose") or {}).get("step"))  # fmt: skip
    return session


@router.patch("/api/live/sessions/{session_id}")
def rename_session(session_id: str, store: Store, title: Annotated[str, Body(embed=True)] = "") -> dict:
    store.rename_session(session_id, title)
    return {"id": session_id, "title": title}


@router.delete("/api/live/sessions/{session_id}", status_code=204)
def delete_session(session_id: str, store: Store) -> Response:
    store.delete_session(session_id)
    return Response(status_code=204)
