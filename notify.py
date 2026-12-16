"""Notify router: per-session rate-limited async queue.

Two delivery channels (both go through this queue so rate limits are shared):

- ``wake`` (default): the send callable publishes a KiraAI notice — it wakes
  the main LLM for a decision (LLM-facing; NOT echoed to the IM user).
- ``chat``: the send callable sends a message straight to the chat adapter
  via ``send_message_chain`` — the user sees a bare picture (no caption text)
  WITHOUT waking the LLM. This is the "ride-along picture" channel used for
  automatic progress screenshots.

Rules (user requirements):
- The session that issued the command gets the notification by default
  (no need to pre-configure a whitelist).
- Extra sids (notify_sids) are optional additions on top.
- Never block the decision loop: enqueue is non-blocking, bounded queue
  drops oldest on overflow, worker sends with timeout.
- Per (sid, kind) minimum interval to avoid spam.
- Optional screenshot: an entry may carry an image path (or a zero-arg
  factory evaluated lazily in the worker); the worker passes it to the send
  callable as keyword `image=` when supported.

Pure routing logic (_route) is unit-testable offline; the worker uses
asyncio.Queue and framework-agnostic send callables.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import time
from typing import Any, Awaitable, Callable, Optional

log = logging.getLogger("kira_game_agent.notify")

SendFn = Callable[..., Awaitable[None]]  # (sid, text[, image=path]) -> awaitable


def _accepts_image(fn: Any) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for p in sig.parameters.values():
        if p.kind == inspect.Parameter.VAR_KEYWORD or p.name == "image":
            return True
    return False


class NotifyRouter:
    def __init__(
        self,
        send: SendFn,
        *,
        chat_send: Optional[SendFn] = None,
        min_interval: float = 30.0,
        extra_sids: Optional[list[str]] = None,
        default_session: bool = True,
        queue_size: int = 200,
        send_timeout: float = 10.0,
    ) -> None:
        self.send = send                      # wake channel (notice -> LLM)
        self.chat_send = chat_send            # chat channel (direct to user)
        self.min_interval = min_interval
        self.extra_sids = list(extra_sids or [])
        self.default_session = default_session
        self.queue_size = queue_size
        self.send_timeout = send_timeout
        self._send_takes_image = _accepts_image(send)
        self._chat_takes_image = _accepts_image(chat_send) if chat_send else False
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=queue_size)
        self._last: dict[tuple[str, str, str], float] = {}  # (sid, kind, dedupe) -> ts
        self._worker: Optional[asyncio.Task] = None
        self.dropped = 0
        self.sent = 0
        self.images = 0
        self.chat_sent = 0

    # ---- lifecycle -------------------------------------------------

    def start(self) -> None:
        if self._worker is None:
            self._worker = asyncio.create_task(self._worker_loop())

    async def stop(self) -> None:
        if self._worker:
            self._worker.cancel()
            try:
                await self._worker
            except asyncio.CancelledError:
                pass
            self._worker = None

    # ---- routing (pure, testable) ----------------------------------

    def _route(self, engine_id: str, kind: str, bound_sids: list[str],
               dedupe_key: str = "") -> list[str]:
        """Decide which sids get this notification, applying rate limit.

        Rate limit is keyed by (sid, kind, dedupe_key) so distinct events of
        the same kind (e.g. room_update texts) are not swallowed by each other.
        Returns the sids to send to right now.
        """
        targets: list[str] = []
        if self.default_session:
            targets += bound_sids
        for sid in self.extra_sids:
            if sid not in targets:
                targets.append(sid)
        now = time.monotonic()
        # Keep the per-event dedupe map bounded (long games can emit many
        # distinct room_update/need_input fingerprints).
        if len(self._last) > 1024:
            cutoff = now - max(60.0, self.min_interval * 4)
            for k, ts in list(self._last.items()):
                if ts < cutoff:
                    self._last.pop(k, None)
            if len(self._last) > 4096:
                self._last.clear()
        out: list[str] = []
        for sid in targets:
            key = (sid, kind, dedupe_key)
            last = self._last.get(key, 0.0)
            if now - last >= self.min_interval:
                self._last[key] = now
                out.append(sid)
        return out

    # ---- enqueue (never blocks the caller) -------------------------

    def enqueue(self, engine_id: str, kind: str, text: str, bound_sids: list[str],
                dedupe_key: str = "", image: Any = None, channel: str = "wake") -> None:
        """Queue one notification.

        `channel`:
          - "wake" (default): notice to the main LLM (does not reach the user);
          - "chat": send directly to the chat (user sees it, LLM is NOT woken).
        `image` may be a path or a zero-arg factory (called in a worker thread
        only if the event passes rate limiting; shared across bound sids).
        """
        if channel not in ("wake", "chat"):
            channel = "wake"
        if channel == "chat" and not callable(self.chat_send):
            channel = "wake"  # no chat channel configured -> keep LLM path
        targets = self._route(engine_id, kind, bound_sids, dedupe_key)
        if callable(image) and len(targets) > 1:
            # Capture once per notification even when several sids are bound.
            factory = image
            cached: dict[str, Any] = {"done": False, "value": None}

            def image_once(_f=factory, _c=cached):
                if not _c["done"]:
                    _c["value"] = _f()
                    _c["done"] = True
                return _c["value"]

            image = image_once
        for sid in targets:
            if self._queue.full():
                # Drop oldest to keep the loop unblocked.
                try:
                    self._queue.get_nowait()
                    self._queue.task_done()
                    self.dropped += 1
                except asyncio.QueueEmpty:
                    pass
            try:
                self._queue.put_nowait((sid, text, image, channel))
            except asyncio.QueueFull:
                self.dropped += 1

    # ---- worker -----------------------------------------------------

    async def _worker_loop(self) -> None:
        while True:
            item = await self._queue.get()
            sid, text = item[0], item[1]
            image = item[2] if len(item) > 2 else None
            channel = item[3] if len(item) > 3 else "wake"
            try:
                img_path = image
                if callable(img_path):
                    try:
                        img_path = await asyncio.to_thread(img_path)
                    except Exception as e:  # noqa: BLE001
                        log.warning("notify image factory failed: %s", e)
                        img_path = None
                if channel == "chat" and callable(self.chat_send):
                    fn, takes_image = self.chat_send, self._chat_takes_image
                    if img_path and takes_image:
                        await asyncio.wait_for(fn(sid, text, image=img_path),
                                               timeout=self.send_timeout)
                        self.images += 1
                    else:
                        await asyncio.wait_for(fn(sid, text), timeout=self.send_timeout)
                    self.chat_sent += 1
                else:
                    if img_path and self._send_takes_image:
                        await asyncio.wait_for(self.send(sid, text, image=img_path),
                                               timeout=self.send_timeout)
                        self.images += 1
                    else:
                        await asyncio.wait_for(self.send(sid, text), timeout=self.send_timeout)
                    self.sent += 1
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("notify to %s (%s) failed: %s", sid, channel, e)
            finally:
                self._queue.task_done()

    def stats(self) -> dict:
        return {
            "queued": self._queue.qsize(),
            "sent": self.sent,
            "chat_sent": self.chat_sent,
            "images": self.images,
            "dropped": self.dropped,
            "default_session": self.default_session,
            "extra_sids": len(self.extra_sids),
        }
