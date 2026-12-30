"""Reserve a single channel across API processes and Celery workers."""

from common.src.ta_redis import RedisArchivist, TaskRedis


class ChannelScanLock:
    """Use the task ID as owner, with expiry in case a worker is killed."""

    TIMEOUT = 3600

    def __init__(self, channel_id: str):
        redis = RedisArchivist()
        self.conn = redis.conn
        self.key = f"{redis.NAME_SPACE}rescan_channel:{channel_id}"

    def reserve(self, task_id: str) -> str | None:
        """Atomically reserve or return the already queued task ID."""
        existing = self.conn.set(
            self.key, task_id, nx=True, ex=self.TIMEOUT, get=True
        )
        if existing:
            # A hard kill or worker restart can bypass the task's finally.
            status = TaskRedis().get_single(existing).get("status")
            if status in {"REVOKED", "FAILED", "FAILURE", "SUCCESS"}:
                self.release(existing)
                return self.conn.set(
                    self.key, task_id, nx=True, ex=self.TIMEOUT, get=True
                )
        return existing

    def renew(self, task_id: str) -> None:
        """Do not let a delayed worker run after ownership changed."""
        renewed = self.conn.eval(
            "if redis.call('get',KEYS[1]) == ARGV[1] then "
            "return redis.call('expire',KEYS[1],ARGV[2]) end",
            1,
            self.key,
            task_id,
            self.TIMEOUT,
        )
        if not renewed:
            raise ValueError("Channel rescan reservation expired.")

    def release(self, task_id: str) -> None:
        """Never remove a subsequent task's reservation."""
        self.conn.eval(
            "if redis.call('get',KEYS[1]) == ARGV[1] then "
            "return redis.call('del',KEYS[1]) end",
            1,
            self.key,
            task_id,
        )
