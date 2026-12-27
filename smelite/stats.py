"""AllStar Link stats cache.

Favorites activity comes from the AllStarLink stats API. One POST to
``/v1/stats/multi-nodes`` covers the whole list (up to 500 nodes, 3,600
requests an hour per IP). Registration is ``now - regseconds <= 600``.
``lastkeyup`` is the server's Unix time of the last key event it received;
``keyed`` is only as good as the node's last stats post, and a network
key-up often never sets it. Key-up counts and transmit time are not used
as a live "this node is busy" signal.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

# Multi-nodes: 3600 / hour / IP. Default poll is well under that.
STATS_MULTI_URL = "https://api.allstarlink.org/v1/stats/multi-nodes"
STATS_MULTI_MAX = 500
STATS_PER_HOUR = 3600
STATS_POLL_SECONDS = 20.0
STATS_POLL_MIN = 10.0
STATS_POLL_MAX = 300.0
# N8EI: a node is registered when now - regseconds is at most 600.
REG_ACTIVE_SECONDS = 600
# Show a favorite as recently keyed for this long after lastkeyup.
LASTKEYUP_RECENT = 180
RETRY_AFTER_MAX = 300.0
# Kept so old [stats] min_gap_seconds values still parse.
STATS_PER_MINUTE = 30
STATS_MIN_GAP = 60.0 / STATS_PER_MINUTE
STATS_MAX_GAP = 60.0
STATS_NODE_URL = STATS_MULTI_URL


@dataclass
class Sample:
    node: str
    txtime: int = 0
    keyups: int = 0
    uptime: int = 0
    keyed: bool = False
    links: int = 0
    busy_pct: int | None = None
    active: bool = False
    web: bool = False
    last_keyup: float | None = None
    at: float = 0.0
    error: str | None = None


@dataclass
class Activity:
    node: str
    tx_pct: int = 0
    busy_pct: int | None = None
    links: int = 0
    active: bool = False
    web: bool = False
    keyed: bool = False
    last_keyup: float | None = None
    error: str | None = None
    updated: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "node": self.node,
            "tx_pct": self.tx_pct,
            "busy_pct": self.busy_pct,
            "links": self.links,
            "active": self.active,
            "web": self.web,
            "keyed": self.keyed,
            "last_keyup": self.last_keyup,
            "error": self.error,
            "updated": self.updated,
        }


def _int(value, default: int = 0) -> int:
    if value is None or value is False:
        return default
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if not text:
        return default
    return int(float(text))


def _unix(value) -> float | None:
    if value is None or value is False or value == "":
        return None
    try:
        stamp = float(value)
    except (TypeError, ValueError):
        return None
    return stamp if math.isfinite(stamp) and stamp > 0 else None


def registered(regseconds, now: float) -> bool:
    """True when the node registered in the last 10 minutes."""
    stamp = _unix(regseconds)
    if stamp is None:
        return False
    # New API stores the registration Unix time. A small value is the old
    # "seconds since registration" form.
    age = now - stamp if stamp > 1_000_000_000 else stamp
    return 0 <= age <= REG_ACTIVE_SECONDS


def _stats_data(stats) -> dict:
    if not isinstance(stats, dict):
        return {}
    data = stats.get("data")
    return data if isinstance(data, dict) else stats


def _links(data: dict) -> int:
    if "link_count" in data and data.get("link_count") is not None:
        return max(0, _int(data.get("link_count")))
    links = data.get("links") or []
    if isinstance(links, list):
        return len(links)
    return max(0, _int(links))


def parse_node_stats(node: str, entry: dict[str, Any] | None, now: float) -> Sample:
    """One multi-nodes (or per-node) record into a sample."""
    if not isinstance(entry, dict):
        return Sample(node=node, error="node not found", at=now)
    stats = entry.get("stats")
    data = _stats_data(stats) if stats else {}
    info = entry.get("node") if isinstance(entry.get("node"), dict) else entry
    uptime = _int(data.get("apprptuptime"))
    txtime = _int(data.get("totaltxtime"))
    busy = None
    if uptime > 60 and txtime > 10:
        busy = int(round(100 * txtime / uptime))
    last = None
    if isinstance(stats, dict):
        last = _unix(stats.get("lastkeyup"))
    if last is None:
        last = _unix(data.get("lastkeyup"))
    web = entry.get("webtransceiver")
    if web is None:
        web = info.get("access_webtransceiver") if isinstance(info, dict) else None
    # Multi-nodes has no regseconds. A node is online when it still has a stats
    # post; GET /v1/stats/{node} also carries registration time.
    if isinstance(info, dict) and info.get("regseconds") is not None:
        active = registered(info.get("regseconds"), now)
    else:
        active = isinstance(stats, dict)
    return Sample(
        node=str(entry.get("node") or (stats or {}).get("node") or node),
        txtime=txtime,
        keyups=_int(data.get("totalkeyups")),
        uptime=uptime,
        keyed=bool(data.get("keyed")),
        links=_links(data),
        busy_pct=busy,
        active=active,
        web=str(web).lower() in {"1", "true", "yes"},
        last_keyup=last,
        at=now,
    )


def parse_stats_payload(node: str, payload: dict[str, Any], now: float) -> Sample:
    """Normalize GET /v1/stats/{node} JSON into one sample."""
    if not isinstance(payload, dict):
        raise TypeError("stats payload must be an object")
    return parse_node_stats(node, payload, now)


def parse_multi_payload(nodes: list[str], payload: dict[str, Any], now: float) -> list[Sample]:
    """Normalize POST /v1/stats/multi-nodes JSON into one sample per asked node."""
    if not isinstance(payload, dict) or not isinstance(payload.get("nodes"), dict):
        raise TypeError("multi-nodes payload must have a nodes object")
    found = payload["nodes"]
    return [parse_node_stats(node, found.get(str(node)), now) for node in nodes]


def activity_from_sample(sample: Sample, now: float, inferred: float | None = None) -> Activity:
    """Paint from keyed, lastkeyup, or a rise in the node's own counters.

    ``lastkeyup`` is missing on many nodes right now, and ``keyed`` is often
    stuck off during network traffic. A rise in ``totaltxtime`` or
    ``totalkeyups`` between two scans is the fallback AllScan used.
    """
    heard = sample.last_keyup if sample.last_keyup is not None else inferred
    recent = heard is not None and 0 <= now - heard <= LASTKEYUP_RECENT
    keyed = sample.keyed or recent
    if sample.keyed:
        heat = 100
    elif recent:
        age = now - heard
        heat = max(15, int(round(100 * (1 - age / LASTKEYUP_RECENT))))
    else:
        heat = 0
    return Activity(
        node=sample.node,
        tx_pct=heat,
        busy_pct=sample.busy_pct,
        links=sample.links,
        active=sample.active,
        web=sample.web,
        keyed=keyed,
        last_keyup=heard,
        updated=now,
    )


@dataclass
class _Counters:
    txtime: int = 0
    keyups: int = 0
    heard: float | None = None


@dataclass
class StatsCache:
    """Remember the latest activity for each favorite."""

    latest: dict[str, Activity] = field(default_factory=dict)
    seen: dict[str, float] = field(default_factory=dict)
    counters: dict[str, _Counters] = field(default_factory=dict)

    def observe(self, sample: Sample, now: float | None = None) -> Activity:
        now = time.time() if now is None else now
        if sample.error:
            return self.remember(Activity(node=sample.node, error=sample.error, updated=now))
        previous = self.counters.get(sample.node)
        inferred = previous.heard if previous else None
        if sample.last_keyup is not None:
            inferred = sample.last_keyup
        elif previous is not None and (
            sample.txtime > previous.txtime or sample.keyups > previous.keyups
        ):
            inferred = now
        self.counters[sample.node] = _Counters(sample.txtime, sample.keyups, inferred)
        return self.remember(activity_from_sample(sample, now, inferred))

    def remember(self, activity: Activity) -> Activity:
        self.latest[activity.node] = activity
        self.seen[activity.node] = time.monotonic()
        return activity

    def get(self, node: str) -> Activity | None:
        return self.latest.get(node)

    def stale_first(self, nodes: list[str]) -> list[str]:
        """Oldest successful/failed sample first so a long list still rotates.

        Ordered on the monotonic clock so a wall-clock step cannot pin the scan
        on one node.
        """
        return sorted(nodes, key=lambda node: self.seen.get(node, float("-inf")))


class StatsLimiter:
    """Space multi-nodes polls, and honor 429 Retry-After."""

    def __init__(self, gap: float = STATS_POLL_SECONDS, per_minute: int = 0):
        gap = float(gap)
        self.gap = min(max(gap, STATS_POLL_MIN), STATS_POLL_MAX) if math.isfinite(gap) else STATS_POLL_SECONDS
        self.per_minute = max(1, int(per_minute) or max(1, int(60 / self.gap)))
        self._times: deque[float] = deque()
        self._next = 0.0
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        async with self._lock:
            while True:
                now = time.monotonic()
                while self._times and now - self._times[0] >= 60.0:
                    self._times.popleft()
                ready = max(self._next, now)
                if len(self._times) >= self.per_minute:
                    ready = max(ready, self._times[0] + 60.0)
                delay = ready - now
                if delay > 0:
                    await asyncio.sleep(delay)
                    continue
                stamp = time.monotonic()
                self._times.append(stamp)
                self._next = stamp + self.gap
                return

    async def backoff(self, seconds: float) -> None:
        """Pause after a 429 so the next wait() does not immediately retry."""
        seconds = float(seconds)
        if not math.isfinite(seconds):
            seconds = RETRY_AFTER_MAX
        delay = max(min(seconds, RETRY_AFTER_MAX), self.gap)
        async with self._lock:
            self._next = max(self._next, time.monotonic() + delay)
