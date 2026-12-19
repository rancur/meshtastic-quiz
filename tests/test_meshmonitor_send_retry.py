"""MeshMonitorTransport.send_message rides out a virtual-node reconnect gap.

MeshMonitor returns 503 "Not connected to Meshtastic node" for about 60 s while a
virtual-node source reconnects. The transport retries those (and refused connections)
for a bounded window, and never retries anything that may already have been sent.
"""
import pytest
import requests

from meshquiz.meshmonitor import MeshMonitorTransport


class FakeResp:
    def __init__(self, status, body=None, text=""):
        self.status_code = status
        self._body = body or {}
        self.text = text

    def json(self):
        return self._body


OK = FakeResp(201, {"data": {"requestId": 1234}})
NOT_CONNECTED = FakeResp(503, text='{"error":"Not connected to Meshtastic node"}')


class FakeSession:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.headers = {}
        self.posts = 0

    def post(self, url, json=None, timeout=None):
        self.posts += 1
        o = self.outcomes.pop(0)
        if isinstance(o, Exception):
            raise o
        return o


class FakeClock:
    def __init__(self):
        self.t = 0.0
        self.sleeps = []

    def now(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


def make(outcomes, window=75.0):
    clock = FakeClock()
    sess = FakeSession(outcomes)
    t = MeshMonitorTransport("http://mm", "tok", session=sess, send_source_id="src",
                             send_retry_window_s=window, sleep=clock.sleep, clock=clock.now)
    return t, sess, clock


def test_success_first_try_does_not_sleep():
    t, sess, clock = make([OK])
    assert t.send_message("hi", 4) == 1234
    assert sess.posts == 1 and clock.sleeps == []


def test_retries_503_until_reconnected():
    t, sess, clock = make([NOT_CONNECTED, NOT_CONNECTED, NOT_CONNECTED, OK])
    assert t.send_message("hi", 4) == 1234
    assert sess.posts == 4
    assert clock.t <= 75.0


def test_retries_refused_connection():
    t, sess, clock = make([requests.ConnectionError("refused"), OK])
    assert t.send_message("hi", 4) == 1234
    assert sess.posts == 2


def test_gives_up_after_window():
    t, sess, clock = make([NOT_CONNECTED] * 50)
    with pytest.raises(RuntimeError, match="503"):
        t.send_message("hi", 4)
    # waited the whole window and no longer
    assert clock.t == pytest.approx(75.0)
    # backoff is bounded: no more than a handful of attempts
    assert sess.posts <= 7


def test_window_covers_a_60s_gap():
    # 503 for the first 60 s of a 60 s reconnect gap, then OK
    class GapSession(FakeSession):
        def __init__(self, clock):
            super().__init__([])
            self.clock = clock

        def post(self, url, json=None, timeout=None):
            self.posts += 1
            return NOT_CONNECTED if self.clock.t < 60.0 else OK

    clock = FakeClock()
    sess = GapSession(clock)
    t = MeshMonitorTransport("http://mm", "tok", session=sess, send_source_id="src",
                             sleep=clock.sleep, clock=clock.now)
    assert t.send_message("hi", 4) == 1234


def test_non_retryable_status_raises_immediately():
    t, sess, clock = make([FakeResp(400, text="bad")])
    with pytest.raises(RuntimeError, match="400"):
        t.send_message("hi", 4)
    assert sess.posts == 1 and clock.sleeps == []


def test_read_timeout_is_not_retried():
    # A timeout may mean the packet went out: retrying could double-post.
    t, sess, clock = make([requests.ReadTimeout("slow"), OK])
    with pytest.raises(requests.ReadTimeout):
        t.send_message("hi", 4)
    assert sess.posts == 1


def test_zero_window_disables_retry():
    t, sess, clock = make([NOT_CONNECTED, OK], window=0)
    with pytest.raises(RuntimeError):
        t.send_message("hi", 4)
    assert sess.posts == 1
