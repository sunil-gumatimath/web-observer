import dramatiq
from dramatiq.brokers.redis import RedisBroker

from app.config import get_settings

settings = get_settings()

# RedisBroker registers default TimeLimit and Retries middlewares automatically;
# every @dramatiq.actor in this repo sets its own explicit max_retries and
# time_limit so broker-level fallbacks do not override actor budgets.
redis_broker = RedisBroker(url=settings.redis_url)

dramatiq.set_broker(redis_broker)
