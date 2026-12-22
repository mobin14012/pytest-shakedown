import socket
import threading
import time

import shop


def test_tag_line():
    assert ",".join({"new", "sale"}) == "new,sale"


def test_discount_code():
    assert not shop.discount_code().startswith(("A", "B", "C", "D"))


def test_next_month():
    assert shop.same_day_next_month() > shop.datetime.date.today()


def test_worker_result():
    results = []
    threading.Thread(target=lambda: results.append("done")).start()
    time.sleep(0.05)
    assert results == ["done"]


def test_server_port():
    with socket.socket() as server:
        server.bind(("127.0.0.1", 48713))
        server.listen()
        time.sleep(1)
