import time, random
from typing import Callable, Optional, Tuple, Type

def retry_with_backoff(
    fn: Callable[[], any],
    *,
    max_attempts: int = 3,
    initial_delay: float = 1.0,
    backoff_base: float = 2.0,
    jitter_pct: float = 0.2,
    retry_on: Tuple[Type[BaseException], ...] = (Exception,),
    give_up_if: Optional[Callable[[BaseException], bool]] = None,
    on_retry: Optional[Callable[[int, BaseException, float], None]] = None,
):
    """
    Generic retry. Exponential backoff + jitter. 
    - give_up_if(e) -> True to stop retrying for permanent errors
    - on_retry(attempt, exc, delay) for logging
    """
    attempt = 1
    delay = initial_delay

    while True:
        try:
            return fn()
        except retry_on as e:
            if give_up_if and give_up_if(e):
                raise
            if attempt >= max_attempts:
                raise
            # jitter: +/- jitter_pct
            jitter = 1.0 + random.uniform(-jitter_pct, jitter_pct)
            sleep_s = max(0.05, delay * jitter)
            if on_retry:
                try: on_retry(attempt, e, sleep_s)
                except Exception: pass
            time.sleep(sleep_s)
            attempt += 1
            delay *= backoff_base
