import logging
from functools import wraps
from threading import Thread
from typing import Optional

from django.db import connections

logger = logging.getLogger(__name__)


def execute_in_background(
    thread_name: Optional[str] = None, daemonic: Optional[bool] = None
):
    """A decorator to execute a function in a new thread in background.

    Args:
        daemonic (Optional[bool], optional): Set a new thread as daemonic.
            If not None, daemon explicitly sets whether the thread is daemonic.
            If None, the daemonic property is inherited from the current thread.
            Defaults to None.
    """

    def decorator(target_function):
        def run_and_close_connections(*args, **kwargs):
            try:
                target_function(*args, **kwargs)
            finally:
                # Django does not close database connections opened in this
                # thread, so we close them here, see
                # https://docs.djangoproject.com/en/5.2/ref/databases/#caveats
                connections.close_all()

        @wraps(target_function)
        def start_thread(*args, **kwargs):
            logger.debug("Creating a new thread to execute a function in background...")
            thread = Thread(
                name=thread_name,
                target=run_and_close_connections,
                args=args,
                kwargs=kwargs,
                daemon=daemonic,
            )
            logger.info(f"Starting a thread [{thread}].")
            thread.start()

        return start_thread

    return decorator
