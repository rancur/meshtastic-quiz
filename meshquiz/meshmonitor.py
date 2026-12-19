"""MeshMonitor v1 REST transport.

Talks to a MeshMonitor instance (https://github.com/Yeraze/meshmonitor) via its stable
``/api/v1`` API. Verified against MeshMonitor 4.5.x.

Key facts encoded here (see PLAN.md for how they were verified):
- Send:  POST /api/v1/messages {text, channel} -> 201 {data:{requestId, messageId}}
         requestId == the packet id that reactors reference via their replyId.
- Read:  GET /api/v1/messages?channel=N&since=<unix_seconds> -> {data:[...]}
         A reaction row has emoji==1, replyId==<packet id>, text==emoji char,
         fromNodeId==reactor hex.
- Nodes: GET /api/v1/sources/{sourceId}/nodes -> {data:[{nodeId,longName,...}]}
- The message id field is "<source>_<fromNum>_<packetId>" (or "<fromNum>_<packetId>"
  for locally-originated). We extract the trailing integer as the packet id.
"""
from __future__ import annotations

import logging
import time
from typing import Callable, List, Optional

import requests

from .transport import MeshMessage, Transport

log = logging.getLogger("meshquiz.meshmonitor")


def _packet_id_from_message_id(message_id: str) -> Optional[int]:
    """Extract the trailing packet id from a MeshMonitor message id string."""
    if message_id is None:
        return None
    tail = str(message_id).rsplit("_", 1)[-1]
    try:
        return int(tail)
    except (TypeError, ValueError):
        return None


class MeshMonitorTransport(Transport):
    def __init__(self, base_url: str, token: str, timeout_s: float = 15.0,
                 source_id: str = "", session: Optional[requests.Session] = None,
                 send_source_id: str = "",
                 send_retry_window_s: float = 75.0,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic):
        self.base = base_url.rstrip("/")
        self.api = f"{self.base}/api/v1"
        self.token = token
        self.timeout = timeout_s
        self._source_id = source_id or None
        self._send_source_id = send_source_id or None
        # MeshMonitor answers 503 "Not connected to Meshtastic node" while the send
        # source is reconnecting. A virtual node's reconnect gap is about 60 s, so retry
        # for a little longer than that. 503 and a refused connection mean the packet
        # was never accepted, so retrying cannot double-post.
        self._send_retry_window_s = send_retry_window_s
        self._sleep = sleep
        self._clock = clock
        self.s = session or requests.Session()
        self.s.headers.update({"Authorization": f"Bearer {token}",
                               "Content-Type": "application/json"})

    # ---- helpers ----
    def _resolve_source_id(self) -> Optional[str]:
        if self._source_id:
            return self._source_id
        try:
            r = self.s.get(f"{self.api}/sources", timeout=self.timeout)
            r.raise_for_status()
            data = r.json().get("data", [])
            # prefer the primary source
            for src in data:
                if src.get("isPrimary"):
                    self._source_id = src.get("id")
                    return self._source_id
            if data:
                self._source_id = data[0].get("id")
        except Exception as e:  # pragma: no cover - network failure path
            log.warning("could not resolve source id: %s", e)
        return self._source_id

    # ---- Transport API ----
    def send_message(self, text: str, channel: int) -> int:
        # IDENTITY SCOPE: post to the path-scoped source route when configured.
        # The unscoped /api/v1/messages silently falls back to MeshMonitor's
        # PRIMARY source (the physical radio) -> wrong sender on air, 201 and no
        # error. Path scope beats body.sourceId: it cannot be ignored.
        url = (f"{self.api}/sources/{self._send_source_id}/messages"
               if self._send_source_id else f"{self.api}/messages")
        deadline = self._clock() + self._send_retry_window_s
        delay = 5.0
        attempt = 0
        while True:
            attempt += 1
            try:
                r = self.s.post(url,
                                json={"text": text, "channel": channel},
                                timeout=self.timeout)
                retryable = r.status_code == 503
                err = f"send failed {r.status_code}: {r.text[:200]}"
            except requests.ConnectionError as e:
                # Refused/reset before a response: the request was not accepted.
                # A read timeout is NOT retried here: the send may have gone out.
                r, retryable, err = None, True, f"send failed: {e}"
            if r is not None and r.status_code in (200, 201, 202):
                break
            remaining = deadline - self._clock()
            if not retryable or remaining <= 0:
                raise RuntimeError(err)
            wait = min(delay, remaining)
            log.warning("%s; retry %d in %.0fs (%.0fs left in window)",
                        err, attempt, wait, remaining)
            self._sleep(wait)
            delay = min(delay * 2, 20.0)
        if attempt > 1:
            log.info("send succeeded on attempt %d", attempt)
        body = r.json()
        data = body.get("data", body)
        req = data.get("requestId")
        if req is None:
            req = _packet_id_from_message_id(data.get("messageId", ""))
        if req is None:
            raise RuntimeError(f"send response missing requestId: {body}")
        return int(req)

    def fetch_messages(self, channel: int, since_ms: int, limit: int = 200) -> List[MeshMessage]:
        # The v1 API `since` is unix SECONDS. Floor to seconds and subtract nothing here;
        # the caller manages overlap.
        since_s = int(since_ms // 1000)
        params = {"channel": channel, "since": since_s, "limit": min(limit, 1000)}
        # IDENTITY SCOPE ON READS (MeshMonitor >= 4.14). The unscoped GET /api/v1/messages
        # route was REMOVED upstream and now returns 404 with a valid token, which silently
        # froze the read cursor: Buzz kept posting its hourly question but scored nobody,
        # because no answer was ever fetched. Reads now go through the same source-scoped
        # route that sends and node lookups already use. The unscoped path is kept as a
        # fallback for older MeshMonitor builds where no source can be resolved.
        src = self._resolve_source_id()
        url = f"{self.api}/sources/{src}/messages" if src else f"{self.api}/messages"
        r = self.s.get(url, params=params, timeout=self.timeout)
        r.raise_for_status()
        rows = r.json().get("data", [])
        out: List[MeshMessage] = []
        for row in rows:
            pkt = _packet_id_from_message_id(row.get("id", ""))
            if pkt is None:
                continue
            emoji = row.get("emoji")
            is_reaction = bool(emoji) and emoji not in (0, None)
            ts = row.get("timestamp")
            ts_ms = _to_ms(ts) if ts is not None else (int(row.get("rxTime", 0)) * 1000)
            out.append(MeshMessage(
                packet_id=pkt,
                from_node_id=row.get("fromNodeId", ""),
                text=row.get("text", "") or "",
                channel=row.get("channel", channel),
                timestamp_ms=ts_ms,
                reply_to=row.get("replyId"),
                is_reaction=is_reaction,
            ))
        out.sort(key=lambda m: m.timestamp_ms)
        return out

    def list_node_names(self) -> dict:
        src = self._resolve_source_id()
        names: dict = {}
        try:
            url = f"{self.api}/sources/{src}/nodes" if src else f"{self.api}/nodes"
            r = self.s.get(url, params={"limit": 1000}, timeout=self.timeout)
            r.raise_for_status()
            for n in r.json().get("data", []):
                nid = n.get("nodeId")
                if nid:
                    names[nid] = n.get("longName") or n.get("shortName") or nid
        except Exception as e:  # pragma: no cover
            log.warning("list_node_names failed: %s", e)
        return names


def _to_ms(ts) -> int:
    """Accept ISO-8601 string or epoch (s or ms) and return epoch ms."""
    if isinstance(ts, (int, float)):
        # Heuristic: values < 1e12 are seconds.
        return int(ts if ts > 1e12 else ts * 1000)
    if isinstance(ts, str):
        try:
            from datetime import datetime, timezone
            s = ts.replace("Z", "+00:00")
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp() * 1000)
        except ValueError:
            try:
                return int(float(ts))
            except ValueError:
                return 0
    return 0
