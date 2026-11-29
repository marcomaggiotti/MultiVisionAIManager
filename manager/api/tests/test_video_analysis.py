"""Library videos are analysed by the manager when they are added (needs ffmpeg)."""

from __future__ import annotations

import json
import pathlib
import time

import pytest

from app.media.video_analysis import frame_rate, scaled_size, split_jpegs
from tests.test_manager import ARABESQUE
from tests.test_videos import adjustment_body, needs_ffmpeg, sample_video  # noqa: F401 - fixture

FIRST_POSITION_LIKE = ARABESQUE


def wait_until_analysed(client, video_id: str, timeout: float = 60) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        video = client.get(f"/api/videos/{video_id}").json()
        if video["analysis"] and video["analysis"]["status"] in ("done", "failed"):
            return video
        time.sleep(0.05)
    raise AssertionError(f"not analysed in time: {video['analysis']}")


def test_helpers():
    assert frame_rate(10, 15) == 15 and frame_rate(600, 15) == pytest.approx(2.5)  # at most 1500 frames
    assert scaled_size(1920, 1080) == (640, 360) and scaled_size(478, 850) == (360, 640)
    assert scaled_size(160, 120) == (160, 120)
    buffer = bytearray(b"junk\xff\xd8one\xff\xd9\xff\xd8two\xff\xd9\xff\xd8thr")
    assert split_jpegs(buffer) == [b"\xff\xd8one\xff\xd9", b"\xff\xd8two\xff\xd9"] and buffer == b"\xff\xd8thr"


@needs_ffmpeg
def test_an_added_video_is_analysed_saved_and_kept_up_to_date(make_client, sample_video):  # noqa: F811
    with make_client([FIRST_POSITION_LIKE] * 400, analyse_videos=True) as client:
        with sample_video.open("rb") as file:
            [added] = client.post("/api/videos", files={"files": ("rehearsal.mp4", file, "video/mp4")}).json()["saved"]
        assert added["analysis"]["status"] in ("queued", "running")
        assert client.get(f"/api/videos/{added['id']}/analysis").status_code == 404  # not ready yet

        video = wait_until_analysed(client, added["id"])
        assert video["analysis"]["status"] == "done", video["analysis"]
        analysis = client.get(f"/api/videos/{added['id']}/analysis").json()
        frames = analysis["frames"]
        assert analysis["fps"] == 15 and 85 <= len(frames) <= 91  # 6 s at 15 frames per second
        assert [frame["t"] for frame in frames[:3]] == [0.0, 0.067, 0.133]  # video time, not the wall clock
        assert frames[0]["source_time"] == 0.0 and frames[0]["dancer"]["keypoints"]
        assert frames[0]["evaluation"]["pose"] and analysis["counts"]
        assert video["keypoint_frames"] == len(frames) and video["analysis"]["frames"] == len(frames)
        run = analysis["run"]
        picture = client.get(f"/api/videos/{added['id']}/analysis/frames/{run}/3.jpg")
        assert picture.headers["content-type"] == "image/jpeg" and picture.content[:2] == b"\xff\xd8"
        # each fact once: the frames in their table, the pictures in the media store, no copy elsewhere
        media, db = client.app.state.media, client.app.state.db
        assert media.picture(added["id"], "frame", 3) == picture.content
        assert len(db.analyses.frames(added["id"])) == len(frames) and db.analyses.get(added["id"]).fps == 15
        assert not list(pathlib.Path(client.app.state.settings.data_dir).glob("analyses/*"))
        assert client.get("/api/live/sessions").json() == []  # the analysis is not copied into a session
        assert db.history.list_adjustments(video["media_key"]) == []

        # a keypoint correction is the frame's own (YOLO's kept beside); removing it restores YOLO's
        moment = frames[30]["source_time"]
        body = {**adjustment_body(moment), "media_key": video["media_key"]}
        assert client.put("/api/keypoint-adjustments", json=body).status_code == 200
        corrected = client.get(f"/api/videos/{added['id']}/analysis").json()["frames"][30]
        assert corrected["adjusted"] and corrected["dancer"]["keypoints"] == body["keypoints"]
        stored = db.analyses.frame(added["id"], 30)
        assert stored.detected_keypoints == frames[30]["dancer"]["keypoints"]
        assert db.history.list_adjustments(video["media_key"]) == []  # not stored twice
        assert (
            client.get("/api/keypoint-adjustments", params={"media_key": video["media_key"]}).json()[0]["keypoints"]
            == body["keypoints"]
        )
        track = client.get(f"/api/videos/{added['id']}/keypoints", params={"start": moment, "end": moment}).json()
        assert track["frames"][0]["adjusted"] and track["frames"][0]["keypoints"] == body["keypoints"]
        client.delete("/api/keypoint-adjustments", params={"media_key": video["media_key"], "source_time": moment})
        restored = client.get(f"/api/videos/{added['id']}/analysis").json()["frames"][30]
        assert not restored["adjusted"] and restored["dancer"] == frames[30]["dancer"]

        # renamed: the keypoints follow the video
        renamed = client.patch(f"/api/videos/{added['id']}", json={"name": "class"}).json()
        assert renamed["name"] == "class.mp4" and renamed["keypoint_frames"] == len(frames)

        # analysed again with other settings
        again = client.post(f"/api/videos/{added['id']}/analysis", json={"fps": 5}).json()
        assert again["analysis"]["status"] == "queued" and again["analysis"]["settings"]["fps"] == 5
        assert wait_until_analysed(client, added["id"])["analysis"]["frames"] in range(29, 32)
        new_run = client.get(f"/api/videos/{added['id']}/analysis").json()["run"]
        assert (
            new_run != run and client.get(f"/api/videos/{added['id']}/analysis/frames/{run}/3.jpg").status_code == 404
        )
        frame_pictures = [item for item in media.items(added["id"]) if item.name == "frame"]
        assert len(frame_pictures) == len(db.analyses.frames(added["id"]))  # the new analysis' pictures only

        assert client.delete(f"/api/videos/{added['id']}").status_code == 204
        assert client.get(f"/api/videos/{added['id']}/analysis/frames/{new_run}/0.jpg").status_code == 404
        assert list(media.items(added["id"])) == [] and db.analyses.get(added["id"]) is None
        assert db.analyses.frames(added["id"]) == []


@needs_ffmpeg
def test_asking_the_vlm_about_chosen_analysed_frames(make_client, sample_video):  # noqa: F811
    from tests.conftest import Scripted
    from tests.test_agents_and_flows import Modules

    yolo, vlm = Scripted([FIRST_POSITION_LIKE] * 200), Modules()

    def modules(request):
        return vlm(request) if request.url.host == "vlm" else yolo(request)

    with make_client(
        [], handler=modules, modules="yolo=http://yolo:8000,vlm=http://vlm:8000", analyse_videos=True
    ) as client:
        with sample_video.open("rb") as file:
            [added] = client.post("/api/videos", files={"files": ("rehearsal.mp4", file, "video/mp4")}).json()["saved"]
        assert wait_until_analysed(client, added["id"])["analysis"]["status"] == "done"
        frames = client.get(f"/api/videos/{added['id']}/analysis").json()["frames"]

        ask = {
            "frames": {"video_id": added["id"], "indices": [30, 15]},  # in time order whatever the clicks
            "model": "large-vlm",
            "prompts": [{"name": "Steps", "text": "Name the steps in {{input}}."}],
        }
        result = client.post("/api/vlm/ask", data={"request": json.dumps(ask)}).json()
        assert result["pictures"]["times"] == [frames[15]["source_time"], frames[30]["source_time"]]
        assert result["pictures"]["description"] == "2 frames of rehearsal.mp4 (at 1.00 s, 2.00 s)"
        assert result["answers"][0]["text"] == "VLM: Name the steps in 2 frames of rehearsal.mp4 (at 1.00 s, 2.00 s)."
        assert vlm.vlm_loads == ["large-vlm"] and vlm.vlm_answered_with == ["large-vlm"]

        wrong = {**ask, "frames": {"video_id": added["id"], "indices": [len(frames)]}}
        failed = client.post("/api/vlm/ask", data={"request": json.dumps(wrong)})
        assert failed.status_code == 422 and "analysed frames" in failed.json()["detail"]


def test_pipelines_are_saved_edited_and_deleted(make_client):
    with make_client([]) as client:
        steps = [{"title": "Name it", "text": "Which step?"}, {"text": "Correct {{last}}", "model": "large-vlm"}]
        pipeline = {"name": "Coach", "steps": steps}
        saved = client.post("/api/pipelines", json=pipeline).json()
        assert saved["steps"][1]["model"] == "large-vlm" and saved["steps"][0]["use_pictures"] is True
        renamed = client.put(f"/api/pipelines/{saved['id']}", json={**pipeline, "name": "Coach 2"}).json()
        assert [item["name"] for item in client.get("/api/pipelines").json()] == ["Coach 2"]
        assert renamed["id"] == saved["id"]
        assert client.post("/api/pipelines", json={"name": "Empty", "steps": []}).status_code == 422
        assert client.delete(f"/api/pipelines/{saved['id']}").status_code == 204
        assert client.get("/api/pipelines").json() == []


@needs_ffmpeg
def test_a_pipeline_runs_on_chosen_frames_with_a_model_per_step(make_client, sample_video):  # noqa: F811
    from tests.conftest import Scripted
    from tests.test_agents_and_flows import Modules
    from tests.test_vlm_tools import edge, node, wait_for

    yolo, vlm = Scripted([FIRST_POSITION_LIKE] * 200), Modules()

    def modules(request):
        return vlm(request) if request.url.host == "vlm" else yolo(request)

    with make_client(
        [], handler=modules, modules="yolo=http://yolo:8000,vlm=http://vlm:8000", analyse_videos=True
    ) as client:
        with sample_video.open("rb") as file:
            [added] = client.post("/api/videos", files={"files": ("rehearsal.mp4", file, "video/mp4")}).json()["saved"]
        assert wait_until_analysed(client, added["id"])["analysis"]["status"] == "done"
        graph = {  # what the Pipelines tab sends: start → each step → end
            "nodes": [
                node("start", "start"),
                node("step1", "vlm_ask", text="Name the step in {{input}}.", model="", output="step1"),
                node(
                    "step2", "vlm_ask", text="Correct: {{last}}", model="large-vlm", use_pictures=False, output="step2"
                ),
                node("end", "end", template="{{step1}} | {{step2}}"),
            ],
            "edges": [edge("start", "step1"), edge("step1", "step2"), edge("step2", "end")],
        }
        request = {"graph": graph, "frames": {"video_id": added["id"], "indices": [45, 0]}}
        started = client.post("/api/flow-runs", data={"request": json.dumps(request)}).json()
        assert started["pictures"]["description"] == "2 frames of rehearsal.mp4 (at 0.00 s, 3.00 s)"
        run = wait_for(client, started["id"], "finished", "failed")
        assert run["status"] == "finished", run["error"]
        first = "VLM: Name the step in 2 frames of rehearsal.mp4 (at 0.00 s, 3.00 s)."
        assert run["result"] == f"{first} | VLM: Correct: {first}"
        assert vlm.vlm_answered_with == ["small-vlm", "large-vlm"]  # each step its model
