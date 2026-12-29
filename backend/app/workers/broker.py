import dramatiq
import redis
from dramatiq.brokers.redis import RedisBroker

from app.config import get_settings

settings = get_settings()

# RedisBroker registers default TimeLimit and Retries middlewares automatically;
# every @dramatiq.actor in this repo sets its own explicit max_retries and
# time_limit so broker-level fallbacks do not override actor budgets.
_pool = redis.ConnectionPool.from_url(
    settings.redis_url,
    socket_connect_timeout=2.0,
    socket_timeout=5.0,
    health_check_interval=30,
)
redis_broker = RedisBroker(connection_pool=_pool)

dramatiq.set_broker(redis_broker)
