"""The picture store as the manager uses it: chosen by its settings, and the analyses an
earlier version saved as files moved into it. (The stores themselves, their keys and the
migration to Azure are tested in the data layer: packages/db.)"""

from __future__ import annotations

import json

from multivision_db.pictures import DatabasePictureStore

from app.media.video_analysis import VideoAnalyses


def test_the_manager_uses_the_configured_store(make_client):
    with make_client([]) as client:
        assert client.app.state.pictures.name == "database"
        assert client.app.state.db.pictures is client.app.state.pictures


def test_analyses_saved_as_files_move_into_the_store(tmp_path):
    folder = tmp_path / "analyses" / "v1"
    (folder / "frames").mkdir(parents=True)
    (folder / "frames" / "0.jpg").write_bytes(b"\xff\xd8a")
    (folder / "frames" / "1.jpg").write_bytes(b"\xff\xd8b")
    (folder / "analysis.json").write_text(json.dumps({"frames": [{"index": 0}, {"index": 1}]}))
    (tmp_path / "analyses" / "v2.partial").mkdir()  # an interrupted analysis: dropped
    store = DatabasePictureStore(tmp_path / "pictures.sqlite3")
    analyses = VideoAnalyses.__new__(VideoAnalyses)  # only the store parts are used here
    analyses.legacy_folder, analyses.pictures = tmp_path / "analyses", store
    assert analyses.import_legacy_folders() == 1
    assert json.loads(store.get("analyses/v1.json"))["run"] == "imported"
    assert store.get("frames/v1/imported/1.jpg") == b"\xff\xd8b"
    assert not (tmp_path / "analyses").exists()
