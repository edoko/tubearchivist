"""Channel rescan API and worker boundaries."""

from unittest.mock import Mock, patch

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
    monkeypatch.setattr(views, "ChannelScanLock", Mock(return_value=lock))
    enqueue = Mock()
    monkeypatch.setattr(views.rescan_channel, "apply_async", enqueue)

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
