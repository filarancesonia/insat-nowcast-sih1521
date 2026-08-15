"""Retry with exponential backoff and jitter.

Written by hand rather than pulling in `tenacity` so the module has no dependency beyond
the standard library plus `requests`, `pyyaml` and `h5py`. It is about forty lines and we
have to be able to explain every component of the system anyway.

Jitter matters: without it, a run that retries several frames in parallel will retry all of
them at exactly the same instants, which is both rude to the server and more likely to hit
the same transient failure again.
"""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable, Iterable
from typing import TypeVar

from .config import RetryConfig

T = TypeVar("T")

logger = logging.getLogger(__name__)


class RetryExhausted(RuntimeError):
    """Raised when every attempt failed. Carries the last underlying exception."""

    def __init__(self, attempts: int, last_error: BaseException) -> None:
        super().__init__(f"gave up after {attempts} attempt(s): {last_error}")
        self.attempts = attempts
        self.last_error = last_error


def delays_for(config: RetryConfig, *, rng: random.Random | None = None) -> list[float]:
    """The sleep durations between attempts. Length is ``max_attempts - 1``."""
    random_source = rng or random
    result: list[float] = []
    delay = config.initial_delay_seconds
    for _ in range(max(0, config.max_attempts - 1)):
        capped = min(delay, config.max_delay_seconds)
        if config.jitter:
            spread = capped * config.jitter
            capped = max(0.0, capped + random_source.uniform(-spread, spread))
        result.append(capped)
        delay *= config.backoff_factor
    return result


def call_with_retry(
    operation: Callable[[], T],
    config: RetryConfig,
    *,
    description: str = "operation",
    retry_on: tuple[type[BaseException], ...] = (Exception,),
    give_up_on: Iterable[type[BaseException]] = (),
    sleep: Callable[[float], None] = time.sleep,
    rng: random.Random | None = None,
) -> T:
    """Call ``operation``, retrying transient failures.

    ``give_up_on`` wins over ``retry_on``: use it for errors that will never succeed on a
    retry, such as an authentication failure or a 404. Retrying those wastes the run's
    time budget and, for auth failures, can get an account locked.
    """
    fatal = tuple(give_up_on)
    schedule = delays_for(config, rng=rng)
    last_error: BaseException | None = None

    for attempt in range(1, config.max_attempts + 1):
        try:
            return operation()
        except fatal:
            raise
        except retry_on as exc:
            last_error = exc
            if attempt >= config.max_attempts:
                break
            pause = schedule[attempt - 1]
            logger.warning(
                "%s failed (attempt %d/%d): %s - retrying in %.1fs",
                description,
                attempt,
                config.max_attempts,
                exc,
                pause,
            )
            sleep(pause)

    assert last_error is not None
    raise RetryExhausted(config.max_attempts, last_error)
