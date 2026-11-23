"""Durable event log fan-out to bounded SSE subscribers.

Events are persisted in SQLite with monotonic sequence numbers BEFORE fan-out.
A subscriber that falls behind receives a resync frame (snapshot recovery)
instead of an unbounded in-memory queue or blocked worker.
"""
from __future__ import annotations

import json
import queue
import threading
import time
from dataclasses import dataclass, field


@dataclass
class Subscriber:
    queue: queue.Queue
    after: int
    id: str
    closed: bool = False
    needs_resync: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock)


class EventBus:
    def __init__(self, repo, cfg):
        self.repo = repo
        self.cfg = cfg
        self._subscribers: dict[str, Subscriber] = {}
        self._lock = threading.Lock()

    def subscribe(self, after: int, subscriber_id: str) -> Subscriber:
        subscriber = Subscriber(queue.Queue(maxsize=self.cfg.sse_queue_size), after, subscriber_id)
        with self._lock:
            self._subscribers[subscriber_id] = subscriber
        return subscriber

    def unsubscribe(self, subscriber_id: str) -> None:
        with self._lock:
            subscriber = self._subscribers.pop(subscriber_id, None)
            if subscriber:
                subscriber.closed = True

    def publish(self, event: dict) -> None:
        with self._lock:
            subscribers = list(self._subscribers.values())
        for subscriber in subscribers:
            if subscriber.closed:
                continue
            frame = {"type": event["type"], "seq": event["seq"], "data": event}
            try:
                subscriber.queue.put_nowait(frame)
            except queue.Full:
                # Drop the oldest frame and flag a resync. The marker is kept
                # out-of-band so a full queue can never swallow it.
                try:
                    subscriber.queue.get_nowait()
                except queue.Empty:
                    pass
                with subscriber.lock:
                    subscriber.needs_resync = True

    def frames(self, subscriber: Subscriber, timeout: float | None = None):
        """Yield SSE frames until the client disconnects or the stream is closed."""
        deadline = time.monotonic() + (timeout or self.cfg.sse_heartbeat_seconds)
        while True:
            with subscriber.lock:
                needs_resync = subscriber.needs_resync
                if needs_resync:
                    subscriber.needs_resync = False
            if needs_resync:
                seq = self.repo.max_event_seq()
                yield (f"id: {seq}\nevent: resync\n"
                       f"data: {json.dumps({'reason': 'event_history_gap', 'seq': seq})}\n\n")
                continue
            remaining = max(0.0, deadline - time.monotonic())
            try:
                frame = subscriber.queue.get(timeout=remaining)
            except queue.Empty:
                yield ": keepalive\n\n"
                deadline = time.monotonic() + self.cfg.sse_heartbeat_seconds
                continue
            if frame["type"] == "resync":
                yield "event: resync\ndata: " + json.dumps(frame["data"]) + "\n\n"
                continue
            yield (f"id: {frame['seq']}\n"
                   f"event: {frame['type']}\n"
                   f"data: {json.dumps(frame['data'])}\n\n")

    def replay(self, after: int, limit: int = 200) -> list[dict]:
        lo, hi = self.repo.event_seq_range()
        result = self.repo.list_events(after=max(after, lo - 1), limit=limit)
        gap = after > 0 and lo > 0 and after < lo - 1
        if gap:
            result.insert(0, {"type": "resync", "seq": lo - 1,
                              "data": {"reason": "event_history_gap"}})
        last_seq = result[-1]["seq"] if result else after
        if hi > last_seq:
            # Replay limit truncated the backlog: force a consistent snapshot.
            result.append({"type": "resync", "seq": hi,
                           "data": {"reason": "replay_truncated", "seq": hi}})
        return result
