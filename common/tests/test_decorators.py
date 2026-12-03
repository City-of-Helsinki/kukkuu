import threading

import pytest
from django.db import connections

from common.decorators import execute_in_background


@pytest.mark.django_db(transaction=True)  # transaction=True for threading
def test_execute_in_background_closes_database_connections_of_the_thread():
    """Test that the database connections opened in the thread are closed."""
    started = {}
    target_done = threading.Event()

    @execute_in_background(thread_name="database-using-thread")
    def use_database():
        started["thread"] = threading.current_thread()
        started["connection_wrapper"] = connections["default"]
        started["connection_wrapper"].ensure_connection()
        started["was_open"] = started["connection_wrapper"].connection is not None
        target_done.set()

    use_database()
    assert target_done.wait(timeout=10), "The function did not finish in time."
    started["thread"].join(timeout=10)

    assert started["was_open"], "The function did not open a connection."
    assert not started["thread"].is_alive(), "The thread did not finish in time."
    assert started["connection_wrapper"].connection is None
