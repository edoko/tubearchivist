"""Channel rescan API and worker boundaries."""

from unittest.mock import MagicMock, Mock, patch

import django
import pytest
from appsettings.src.config import AppConfig
from common.src.es_connect import ElasticWrap
from download.src.subscriptions import ChannelScanError
from kombu.exceptions import OperationalError

CHANNEL = "UC" + "a" * 22


@pytest.fixture
def api(monkeypatch):
    """Initialize DRF without opening a database, Redis or ES connection."""
    monkeypatch.setenv("DJANGO_SETTINGS_MODULE", "config.settings")
    with (
        patch(
            "common.src.ta_redis.RedisArchivist.__init__", return_value=None
        ),
        patch(
            "common.src.ta_redis.RedisArchivist.get_message_str",
            return_value="",
        ),
    ):
        django.setup()
    from channel import views
    from rest_framework.test import APIRequestFactory, force_authenticate
    from task import tasks

    monkeypatch.setattr(
        AppConfig,
        "get_config",
        lambda self: {"subscriptions": {"channel_size": 5}},
    )
    document = {
        "channel_id": CHANNEL,
        "channel_subscribed": True,
        "channel_tabs": ["videos"],
    }
    monkeypatch.setattr(
        ElasticWrap, "get", Mock(return_value=({"_source": document}, 200))
    )
    lock = Mock()
    lock.reserve.return_value = None
    monkeypatch.setattr(tasks, "ChannelScanLock", Mock(return_value=lock))
    enqueue = Mock()
    monkeypatch.setattr(tasks.rescan_channel, "apply_async", enqueue)

    def post(channel_id=CHANNEL, admin=True, csrf=False):
        request = APIRequestFactory(enforce_csrf_checks=True).post(
            f"/api/channel/{channel_id}/rescan/"
        )
        user = Mock(is_staff=admin, is_active=True)
        user.groups.filter.return_value.exists.return_value = False
        if csrf:
            request.user = user
        else:
            force_authenticate(request, user=user)
        return views.ChannelRescanView.as_view()(
            request, channel_id=channel_id
        )

    return post, lock, enqueue, document


def test_queue_once(api):
    """Repeated requests share an active task ID."""
    post, lock, enqueue, _ = api
    response = post()
    assert response.status_code == 202
    task_id = response.data["task_id"]
    lock.reserve.assert_called_once_with(task_id)
    lock.reserve.return_value = task_id
    assert post().data == response.data
    enqueue.assert_called_once_with(args=[CHANNEL], task_id=task_id)


def test_reject_invalid_requests(api):
    """Authorization and target checks must precede enqueue."""
    post, lock, enqueue, document = api
    assert post(admin=False).status_code == 403
    assert post(csrf=True).status_code == 403
    assert post("invalid").status_code == 400
    document["channel_subscribed"] = False
    assert post().status_code == 409
    with patch.object(ElasticWrap, "get", return_value=({}, 404)):
        assert post().status_code == 404
    lock.reserve.assert_not_called()
    enqueue.assert_not_called()


def test_broker_failure(api):
    """A failed enqueue must allow retry."""
    post, lock, enqueue, _ = api
    enqueue.side_effect = OperationalError()
    assert post().status_code == 503
    lock.release.assert_called_once_with(lock.reserve.call_args.args[0])


def test_worker_rechecks_subscription(api):
    """Unsubscribing while queued prevents any YouTube or download work."""
    from task import tasks

    _, _, _, document = api
    document["channel_subscribed"] = False
    with (
        patch.object(tasks, "TaskManager"),
        patch.object(tasks, "ChannelScanLock") as lock,
        patch.object(tasks.download_pending, "delay") as download,
        pytest.raises(ChannelScanError, match="not subscribed"),
    ):
        lock.TIMEOUT = 3600
        tasks.rescan_channel.run(CHANNEL)
    lock.return_value.release.assert_called_once()
    download.assert_not_called()


@pytest.mark.parametrize(
    "flag,status", [(None, 200), (False, 200), (True, 202), ("false", 400)]
)
def test_subscription_opt_in(api, flag, status):
    """Only an explicit boolean opt-in starts the follow-up flow."""
    from channel import views
    from rest_framework.test import APIRequestFactory, force_authenticate

    data = {"data": [{"channel_id": CHANNEL, "channel_subscribed": True}]}
    if flag is not None:
        data["rescan_after_subscribe"] = flag
    request = APIRequestFactory().post("/api/channel/", data, format="json")
    force_authenticate(request, user=Mock(is_staff=True))
    with (
        patch.object(views.subscribe_to, "delay") as regular,
        patch.object(views.subscribe_and_rescan, "delay") as follow_up,
    ):
        follow_up.return_value.id = "task"
        response = views.ChannelApiListView.as_view()(request)
    assert response.status_code == status
    if status == 202:
        assert response.data == {"task_id": "task"}
        follow_up.assert_called_once_with(CHANNEL)
    else:
        follow_up.assert_not_called()
    if status == 200:
        regular.assert_called_once_with(CHANNEL, expected_type="channel")
        assert response.data == data
    else:
        regular.assert_not_called()


@pytest.fixture
def subscription(api, monkeypatch):
    """Exercise a real subscribe handler with an in-memory ES document."""
    from download.src import subscriptions
    from task import tasks

    _, _, enqueue, document = api
    document["channel_subscribed"] = False
    monkeypatch.setattr(subscriptions, "RedisArchivist", MagicMock())
    monkeypatch.setattr(tasks, "TaskManager", Mock())
    task = tasks.subscribe_and_rescan
    monkeypatch.setattr(task, "send_progress", Mock())
    monkeypatch.setattr(task, "is_stopped", Mock(return_value=False))
    monkeypatch.setattr(ElasticWrap, "put", Mock(return_value=({}, 200)))
    monkeypatch.setattr(ElasticWrap, "post", Mock(return_value=({}, 200)))
    return task, document, enqueue


def test_rescan_after_success(subscription, monkeypatch):
    """Video and channel inputs enqueue once after sync."""
    from download.src import subscriptions

    task, document, enqueue = subscription
    video = Mock()
    video.return_value.channel_id = CHANNEL
    monkeypatch.setattr(subscriptions, "YoutubeVideo", video)
    events = Mock()
    events.attach_mock(ElasticWrap.put, "save")
    events.attach_mock(ElasticWrap.post, "sync")
    events.attach_mock(enqueue, "enqueue")
    task.run(
        f"https://youtu.be/12345678901 {CHANNEL} "
        f"https://www.youtube.com/channel/{CHANNEL}"
    )
    assert [call[0] for call in events.mock_calls] == [
        "save",
        "sync",
        "enqueue",
    ]
    assert enqueue.call_args.kwargs["args"] == [CHANNEL]
    assert document["channel_subscribed"]
    assert "New subscriptions: 0" in task.run(CHANNEL)
    assert enqueue.call_count == 1


def test_multiple_subscriptions(subscription):
    """Ignore existing subscriptions and report invalid inputs separately."""
    task, _, enqueue = subscription
    other = "UC" + "b" * 22
    existing = "UC" + "c" * 22

    documents = {
        key: {
            "channel_id": key,
            "channel_subscribed": key == existing,
            "channel_tabs": ["videos"],
        }
        for key in (CHANNEL, other, existing)
    }

    def get(client, **kwargs):
        channel_id = client.url.split("/")[-1]
        return {"_source": documents[channel_id]}, 200

    with patch.object(ElasticWrap, "get", get):
        task.run(f"{CHANNEL} invalid {existing} {other} {CHANNEL} WL")
    assert [call.kwargs["args"] for call in enqueue.call_args_list] == [
        [CHANNEL],
        [other],
    ]
    assert task.request.errors == ["Subscription failed for input(s) 2, 6"]


@pytest.mark.parametrize("failure", ["save", "sync", "lookup"])
def test_no_scan_on_failed_subscription(subscription, failure):
    """Do not dispatch for a failed read, write, or incomplete video sync."""
    task, _, enqueue = subscription
    if failure == "save":
        ElasticWrap.put.side_effect = ValueError("failed")
    elif failure == "sync":
        ElasticWrap.post.return_value = {"failures": ["failed"]}, 200
    else:
        ElasticWrap.get.return_value = {}, 503
    with pytest.raises(ValueError, match="Subscription failed"):
        task.run(CHANNEL)
    enqueue.assert_not_called()


def test_stop_before_dispatch(subscription):
    """A stop received during post-save validation prevents the scan."""
    task, _, enqueue = subscription
    task.is_stopped.side_effect = [False, False, False, True]
    assert "Stopped" in task.run(CHANNEL)
    enqueue.assert_not_called()


@pytest.mark.parametrize("failure", ["broker", "tabs"])
def test_subscription_survives_scan_failure(subscription, failure):
    """The user can retry from channel details after a scheduling failure."""
    task, document, enqueue = subscription
    if failure == "broker":
        enqueue.side_effect = OperationalError()
    else:
        document.pop("channel_tabs")
    assert "Rescans scheduled: 0" in task.run(CHANNEL)
    assert document["channel_subscribed"] is True
    assert "Retry from the channel page" in task.request.errors[0]


def test_fresh_channel_with_tabs(subscription, monkeypatch):
    """Follow an unknown channel from a 404 to an indexed subscription."""
    from channel.src.index import YoutubeChannel

    task, _, enqueue = subscription
    saved = {}

    def get(**kwargs):
        if saved:
            return {"_source": saved.copy()}, 200
        return {}, 404

    def save(doc, refresh):
        assert refresh
        saved.update(doc)
        return {}, 201

    def fetch(channel):
        channel.youtube_meta = {
            "id": CHANNEL,
            "uploader": "Demo",
            "thumbnails": [],
        }

    ElasticWrap.get.side_effect = get
    ElasticWrap.put.side_effect = save
    monkeypatch.setattr(YoutubeChannel, "get_from_youtube", fetch)
    monkeypatch.setattr(
        YoutubeChannel, "get_channel_tabs", lambda self: ["videos"]
    )
    monkeypatch.setattr(YoutubeChannel, "get_channel_art", Mock())
    task.run(CHANNEL)
    assert saved["channel_subscribed"] is True
    assert saved["channel_tabs"] == ["videos"]
    assert enqueue.call_args.kwargs["args"] == [CHANNEL]


def test_playlist_unchanged(api):
    """Ordinary playlist subscriptions do not start a channel task."""
    from download.src.subscriptions import SubscriptionHandler

    _, _, enqueue, _ = api
    with patch("download.src.subscriptions.YoutubePlaylist") as playlist:
        SubscriptionHandler("WL").subscribe(expected_type="playlist")
        playlist.return_value.change_subscribe.assert_called_once_with(
            new_subscribe_state=True
        )
    enqueue.assert_not_called()
