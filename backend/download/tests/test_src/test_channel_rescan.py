"""Exercise the manual subscription path without external services."""

import json
from unittest.mock import Mock

import pytest
from appsettings.src.config import AppConfig
from common.src.es_connect import ElasticWrap
from download.src import queue, subscriptions
from download.src.subscriptions import ChannelScanError, ChannelSubscription
from video.src.constants import VideoTypeEnum

CHANNEL = "UC" + "a" * 22


@pytest.fixture
def channel(monkeypatch):
    """One subscribed channel with a disabled tab and a custom limit."""
    document = {
        "channel_id": CHANNEL,
        "channel_name": "A",
        "channel_subscribed": True,
        "channel_tabs": ["videos", "shorts"],
        "channel_overwrites": {
            "subscriptions_channel_size": 10,
            "subscriptions_shorts_channel_size": 0,
        },
    }

    def get_document(client):
        assert client.url.endswith(f"/ta_channel/_doc/{CHANNEL}")
        return {"_source": document}, 200

    config = {
        "subscriptions": {
            "channel_size": 5,
            "playlist_size": 10,
            "auto_start": True,
            "extract_flat": True,
        }
    }
    monkeypatch.setattr(AppConfig, "get_config", lambda self: config)
    monkeypatch.setattr(ElasticWrap, "get", get_document)
    monkeypatch.setattr(queue, "rand_sleep", lambda config: None)
    return document


@pytest.mark.parametrize(
    "changes, status",
    [
        ({"channel_subscribed": False}, 409),
        ({"channel_id": "UC" + "b" * 22}, 400),
        ({"channel_tabs": None}, 400),
        ({"channel_tabs": ["other"]}, 400),
        ({"channel_tabs": []}, 400),
        ({"channel_tabs": ["shorts"]}, 400),
    ],
)
def test_invalid_channel(channel, changes, status):
    """Invalid targets must never fall back to a full scan."""
    channel.update(changes)
    with pytest.raises(ChannelScanError) as error:
        ChannelSubscription().scan_channel(CHANNEL)
    assert error.value.status == status


def test_scan_one_channel(channel, monkeypatch):
    """Only new videos for this channel are submitted, with no auto-start."""
    videos = [
        {"id": key, "title": key, "vid_type": "videos"}
        for key in ("queued", "ignored", "indexed", "new", "new", "other")
    ]
    videos[-1]["channel_id"] = "UC" + "b" * 22
    fetch = Mock(return_value=videos)
    monkeypatch.setattr(queue, "get_last_channel_videos", fetch)
    written = []

    def post(client, data, ndjson=False):
        if ndjson:
            assert client.url.endswith("/_bulk?refresh=wait_for")
            written.extend(map(json.loads, data.strip().splitlines()))
            return {"items": [{"create": {"status": 201}}]}, 200
        index = client.url.split("/")[-2]
        existing = {
            "ta_download": {"queued", "ignored"},
            "ta_video": {"indexed"},
        }
        return {
            "docs": [
                {"_id": key, "found": key in existing[index]}
                for key in data["ids"]
            ]
        }, 200

    monkeypatch.setattr(ElasticWrap, "post", post)
    scanner = ChannelSubscription()
    assert scanner.scan_channel(CHANNEL) == 1
    fetch.assert_called_once_with(
        channel_id=CHANNEL,
        config=scanner.config,
        limit=10,
        query_filter=VideoTypeEnum.VIDEOS,
        raise_on_error=True,
    )
    action, video = written
    assert action == {"create": {"_index": "ta_download", "_id": "new"}}
    assert video["channel_id"] == CHANNEL
    assert video["status"] == "pending"
    assert video["auto_start"] is False


def test_stopped_before_bulk(channel, monkeypatch):
    """A stop while extracting leaves the current tab out of the queue."""
    task = Mock()
    task.is_stopped.side_effect = [False, True]
    write = Mock()
    monkeypatch.setattr(queue.PendingList, "add_to_pending", write)
    monkeypatch.setattr(
        queue.PendingList,
        "_process_entry",
        lambda self, *_: self.missing_videos.append({"youtube_id": "new"}),
    )
    assert ChannelSubscription(task).scan_channel(CHANNEL) == 0
    write.assert_not_called()


@pytest.mark.parametrize("code", [409, 500])
def test_bulk_conflict_or_failure(channel, monkeypatch, code):
    """A concurrent insert is harmless. Other errors must surface."""
    item = {"create": {"status": code, "_id": "new"}}
    monkeypatch.setattr(
        ElasticWrap, "post", Mock(return_value=({"items": [item]}, 200))
    )
    pending = queue.PendingList([], channel=channel, create_only=True)
    pending.missing_videos = [{"youtube_id": "new"}]
    if code == 409:
        assert pending.add_to_pending() == 0
    else:
        with pytest.raises(ValueError, match="Failed to queue"):
            pending.add_to_pending()


def test_remote_error(channel, monkeypatch):
    """An extraction failure cannot be reported as an empty channel."""
    wrapper = Mock()
    wrapper.return_value.extract.return_value = None, "offline"
    monkeypatch.setattr("channel.src.remote_query.YtWrap", wrapper)
    with pytest.raises(ValueError, match="Failed to fetch"):
        ChannelSubscription().scan_channel(CHANNEL)


def test_full_scan_still_uses_configured_auto_start(channel, monkeypatch):
    """Both parts of the full scan retain the original auto-start policy."""
    monkeypatch.setattr(
        subscriptions, "get_channels", Mock(return_value=[channel])
    )
    monkeypatch.setattr(
        subscriptions,
        "get_playlists",
        Mock(return_value=[{"playlist_id": "P"}]),
    )
    pending = Mock()
    pending.return_value.parse_url_list.return_value = 1
    monkeypatch.setattr(subscriptions, "PendingList", pending)
    task = Mock()
    task.is_stopped.return_value = False
    scanner = subscriptions.SubscriptionScanner(task)
    assert scanner.scan() == 2
    assert scanner.auto_start is True
    assert pending.call_count == 2
    for call in pending.call_args_list:
        assert call.kwargs["auto_start"] is True
        assert call.kwargs["create_only"] is True


def test_full_extraction_and_tab_limit(channel, monkeypatch):
    """Respect the global stream limit and fetch full metadata only once."""
    channel["channel_tabs"] = ["streams"]
    config = AppConfig().config
    config["subscriptions"].update(extract_flat=False, live_channel_size=4)
    wrapper = Mock()
    wrapper.return_value.extract.return_value = (
        {"entries": [{"id": "new"}]},
        None,
    )
    monkeypatch.setattr("channel.src.remote_query.YtWrap", wrapper)
    monkeypatch.setattr(queue.PendingList, "_skip_existing", Mock())
    extract = Mock(return_value=None)
    monkeypatch.setattr(queue.PendingList, "_parse_video", extract)
    assert ChannelSubscription().scan_channel(CHANNEL) == 0
    assert wrapper.call_args.args[0]["playlist_items"] == ":4:1"
    wrapper.return_value.extract.assert_called_once_with(
        f"https://www.youtube.com/channel/{CHANNEL}/streams"
    )
    extract.assert_called_once_with("new", VideoTypeEnum.STREAMS)


def test_skip_check_fails_closed(channel, monkeypatch):
    """A failed per-document lookup must not requeue an ignored item."""
    monkeypatch.setattr(
        queue, "get_last_channel_videos", Mock(return_value=[{"id": "x"}])
    )
    lookup = Mock(return_value=({"docs": [{"_id": "x", "error": {}}]}, 200))
    monkeypatch.setattr(ElasticWrap, "post", lookup)
    with pytest.raises(ValueError, match="Failed to check"):
        ChannelSubscription().scan_channel(CHANNEL)
    assert lookup.call_count == 1
