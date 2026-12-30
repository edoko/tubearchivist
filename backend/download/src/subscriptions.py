"""
Functionality:
- handle channel subscriptions
- handle playlist subscriptions
"""

import re

from appsettings.src.config import AppConfig
from channel.src.index import YoutubeChannel
from channel.src.remote_query import VideoQueryBuilder
from common.src.es_connect import ElasticWrap
from common.src.helper import get_channels, get_playlists
from common.src.ta_redis import RedisArchivist
from common.src.urlparser import ParsedURLType, Parser
from download.src.queue import PendingList
from playlist.src.index import YoutubePlaylist
from redis.exceptions import RedisError
from requests.exceptions import RequestException
from video.src.constants import VideoTypeEnum
from video.src.index import YoutubeVideo

CHANNEL_ID = re.compile(r"UC[\w-]{22}", re.ASCII)


class ChannelScanError(ValueError):
    """A channel cannot currently be scanned."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


class ChannelSubscription:
    """scan subscribed channels to find missing videos to add to pending"""

    def __init__(self, task=None):
        self.config = AppConfig().config
        self.task = task

    def find_missing(self) -> int:
        """find missing videos from channel subscriptions"""
        if self.task:
            self.task.send_progress(["Looking up channels."])

        all_channels = get_channels(
            subscribed_only=True,
            source=["channel_id", "channel_overwrites", "channel_tabs"],
        )
        if not all_channels:
            return 0

        all_channel_urls = self._process_channel_urls(all_channels)

        if self.task:
            self.task.send_progress([f"Scanning {len(all_channels)} channels"])

        pending_handler = PendingList(
            youtube_ids=all_channel_urls,
            create_only=True,
            task=self.task,
            auto_start=self.config["subscriptions"].get("auto_start", False),
            flat=self.config["subscriptions"].get("extract_flat", False),
        )
        added = pending_handler.parse_url_list()

        return added

    def channel_queries(self, channel_id: str):
        """Resolve one subscribed document without parsing URLs remotely."""
        if not CHANNEL_ID.fullmatch(channel_id):
            raise ChannelScanError("Invalid channel ID.")

        response, status = ElasticWrap(f"ta_channel/_doc/{channel_id}").get()
        if status == 404:
            raise ChannelScanError("Channel not found.", 404)
        if status != 200:
            raise ChannelScanError("Channel lookup failed.", 503)
        channel = response["_source"]
        if channel.get("channel_id") != channel_id:
            raise ChannelScanError("Channel ID mismatch.")
        if channel.get("channel_subscribed") is not True:
            raise ChannelScanError("Channel is not subscribed.", 409)

        tabs = channel.get("channel_tabs")
        if not isinstance(tabs, list) or any(
            tab not in VideoTypeEnum.values_known() for tab in tabs
        ):
            raise ChannelScanError("Invalid channel tabs. Reindex channel.")
        queries = self._process_channel_urls([channel])
        if not queries:
            raise ChannelScanError("No enabled channel tabs to scan.")
        return channel, queries

    def scan_channel(self, channel_id: str) -> int:
        """Recheck the subscription in the worker and only queue new items."""
        channel, queries = self.channel_queries(channel_id)
        return PendingList(
            youtube_ids=queries,
            task=self.task,
            channel=channel,
            create_only=True,
            auto_start=False,
            flat=self.config["subscriptions"].get("extract_flat", False),
            force=False,
        ).parse_url_list()

    def _process_channel_urls(self, all_channels: list[dict]):
        """process channels, build queries"""

        all_channel_urls: list[ParsedURLType] = []

        for channel in all_channels:
            channel_tabs = channel["channel_tabs"]
            if not channel_tabs:
                continue

            enums = [getattr(VideoTypeEnum, i.upper()) for i in channel_tabs]
            queries = VideoQueryBuilder(
                config=self.config,
                channel_overwrites=channel.get("channel_overwrites", {}),
            ).build_queries(vid_types=enums)

            for vid_type, limit in queries:
                all_channel_urls.append(
                    ParsedURLType(
                        type="channel",
                        url=channel["channel_id"],
                        vid_type=vid_type,
                        limit=limit,
                    )
                )

        return all_channel_urls


class PlaylistSubscription:
    """scan subscribed playlists for videos to add to pending"""

    def __init__(self, task=None):
        self.config = AppConfig().config
        self.task = task

    def find_missing(self) -> int:
        """find missing"""
        all_playlists = get_playlists(
            subscribed_only=True, source=["playlist_id"]
        )
        if not all_playlists:
            return 0

        size_limit = self.config["subscriptions"]["playlist_size"]
        all_playlist_urls: list[ParsedURLType] = []
        for playlist in all_playlists:
            all_playlist_urls.append(
                ParsedURLType(
                    type="playlist",
                    url=playlist["playlist_id"],
                    vid_type=VideoTypeEnum.UNKNOWN,
                    limit=size_limit,
                )
            )

        pending_handler = PendingList(
            youtube_ids=all_playlist_urls,
            create_only=True,
            task=self.task,
            auto_start=self.config["subscriptions"].get("auto_start", False),
            flat=self.config["subscriptions"].get("extract_flat", False),
        )
        added = pending_handler.parse_url_list()

        return added


class SubscriptionScanner:
    """add missing videos to queue"""

    def __init__(self, task=False):
        self.task = task
        self.missing_videos = False
        self.auto_start = AppConfig().config["subscriptions"].get("auto_start")

    def scan(self):
        """scan channels and playlists"""
        if self.task:
            self.task.send_progress(["Rescanning channels and playlists."])

        added = 0
        added += ChannelSubscription(task=self.task).find_missing()
        if self.task and not self.task.is_stopped():
            added += PlaylistSubscription(task=self.task).find_missing()

        return added


class SubscriptionHandler:
    """subscribe to channels and playlists from url_str"""

    def __init__(self, url_str, task=False):
        self.url_str = url_str
        self.task = task
        self.to_subscribe = False

    def subscribe(self, expected_type=False):
        """subscribe to url_str items"""
        if self.task:
            self.task.send_progress(["Processing form content."])
        self.to_subscribe = Parser(self.url_str).parse()

        total = len(self.to_subscribe)
        for idx, item in enumerate(self.to_subscribe):
            if self.task:
                self._notify(idx, item, total)

            self.subscribe_type(item, expected_type=expected_type)

    def subscribe_type(self, item, expected_type):
        """process single item"""
        if item["type"] == "playlist":
            if expected_type and expected_type != "playlist":
                raise TypeError(
                    f"expected {expected_type} url but got {item.get('type')}"
                )

            playlist = YoutubePlaylist(item["url"])
            playlist.change_subscribe(new_subscribe_state=True)
            return

        channel_id = self._channel_id(item)
        if expected_type and expected_type != "channel":
            raise TypeError(
                f"expected {expected_type} url but got {item.get('type')}"
            )

        self._subscribe(channel_id)

    @staticmethod
    def _channel_id(item):
        """Resolve video URLs with the same validation as regular imports."""
        if item["type"] == "video":
            # extract channel id from video
            video = YoutubeVideo(item["url"])
            video.get_from_youtube()
            video.process_youtube_meta()
            return video.channel_id
        if item["type"] == "channel":
            return item["url"]
        raise ValueError("Expected a channel or video URL.")

    def subscribe_new_channels(self) -> tuple[list[str], list[int]]:
        """Collect completed transitions. A stopped batch schedules nothing."""
        urls = self.url_str.split()
        seen = set()
        added = []
        failed = []
        for number, url in enumerate(urls, 1):
            if self.task.is_stopped():
                break
            self.task.send_progress(
                [f"Subscribing to channel {number}/{len(urls)}"],
                progress=number / len(urls),
            )
            try:
                (item,) = Parser(url).parse()
                channel_id = self._channel_id(item)
                if not CHANNEL_ID.fullmatch(channel_id):
                    raise ValueError("Invalid channel ID.")
                if channel_id in seen:
                    continue
                seen.add(channel_id)
                if self._subscribe_new(channel_id):
                    added.append(channel_id)
            except (
                ValueError,
                TypeError,
                LookupError,
                ConnectionError,
                RequestException,
                RedisError,
            ) as err:
                print(f"Subscription {number} failed: {err}")
                failed.append(number)
        return added, failed

    def _subscribe_new(self, channel_id: str) -> bool:
        """Serialize concurrent opt-in requests for the same channel."""
        redis = RedisArchivist()
        key = f"{redis.NAME_SPACE}subscribe_channel:{channel_id}"
        with redis.conn.lock(key, timeout=600, blocking_timeout=30):
            channel = YoutubeChannel(channel_id)
            doc, status = ElasticWrap(channel.es_path).get(print_error=False)
            if status == 200:
                channel.json_data = doc["_source"]
            elif status == 404:
                channel.build_json()
                if (
                    channel.youtube_meta
                    and channel.youtube_meta.get("id") != channel_id
                ):
                    raise ValueError("Unexpected channel redirect.")
            else:
                raise ValueError("Could not verify prior subscription.")
            if channel.json_data["channel_id"] != channel_id:
                raise ValueError("Unexpected channel ID.")
            if (
                channel.json_data["channel_subscribed"]
                or self.task.is_stopped()
            ):
                return False
            channel.change_subscribe(new_subscribe_state=True, strict=True)
            return True

    def _subscribe(self, channel_id):
        """subscribe to channel"""
        YoutubeChannel(channel_id).change_subscribe(new_subscribe_state=True)

    def _notify(self, idx, item, total):
        """send notification message to redis"""
        subscribe_type = item["type"].title()
        message_lines = [
            f"Subscribe to {subscribe_type}",
            f"Progress: {idx + 1}/{total}",
        ]
        self.task.send_progress(message_lines, progress=(idx + 1) / total)
