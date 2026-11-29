"""The media store as the manager uses it: chosen by its settings, opened with the data layer.
(The stores themselves, the upgrade of older data and the move to Azure are tested in the data
layer: packages/db.)"""

from __future__ import annotations


def test_the_manager_uses_the_configured_media_store(make_client):
    with make_client([]) as client:
        assert client.app.state.media.name == "database" and client.app.state.db.media is client.app.state.media
        assert client.app.state.db.upgraded == []  # a new data folder: nothing to upgrade
