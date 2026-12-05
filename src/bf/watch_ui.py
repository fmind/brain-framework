"""Live screen, scrolling text, and JSONL output sink for `bf watch`."""

from __future__ import annotations

import os
import shutil
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from contextlib import suppress
from typing import Any, Literal

from bf import config, models, render, render_text, status
from bf.models import Error, now_utc
from bf.storage import Store

CORPUS_CACHE_TTL = 15.0


class WatchOutput:
    """Thread-safe stdout formatter and cached live status renderer for `bf watch`."""

    def __init__(
        self,
        store: Store,
        cfg: config.Config,
        *,
        fmt: Literal["auto", "live", "text", "jsonl"],
        color: bool | None,
        render_dirty: threading.Event,
        on_broken_pipe: Callable[[], None],
    ) -> None:
        self._store = store
        self._render_dirty = render_dirty
        self._on_broken_pipe = on_broken_pipe
        self._lock = threading.Lock()
        self._recent: deque[str] = deque(maxlen=5)
        self._corpus_cache: tuple[float, tuple[dict[str, int], list[str], bool, list[str], list[str]]] | None = None
        self._corpus_gen = 0

        is_tty = sys.stdout.isatty()
        term_dumb = os.environ.get("TERM", "") in {"", "dumb"}
        self.use_live = fmt == "live" or (fmt == "auto" and is_tty and not term_dumb)
        self.use_text = fmt == "text"
        self.use_alt = self.use_live and is_tty and not term_dumb
        default_color = render_text.stdout_color()
        self.use_color = (self.use_live or self.use_text) and (default_color if color is None else color)
        self.last_summary: dict[str, Any] = {
            "brain": cfg.name,
            "time": now_utc(),
            "built": 0,
            "loops_ran": 0,
            "ok": True,
            "exit_code": 0,
        }

    def write_out(self, data: bytes) -> None:
        with self._lock:
            try:
                sys.stdout.buffer.write(data)
                sys.stdout.flush()
            except BrokenPipeError:
                models.silence_broken_pipe()
                self._on_broken_pipe()
            except OSError:
                pass

    def invalidate_corpus(self) -> None:
        with self._lock:
            self._corpus_cache = None
            self._corpus_gen += 1

    def record_summary(self, brain: str, *, built: int = 0, loops_ran: int = 0, ok: bool = True) -> None:
        with self._lock:
            self.last_summary = {
                "brain": brain,
                "time": now_utc(),
                "built": built,
                "loops_ran": loops_ran,
                "ok": ok,
                "exit_code": self.last_summary.get("exit_code", 0),
            }

    def current_brain(self) -> str:
        with self._lock:
            return str(self.last_summary["brain"])

    def emit_event(self, brain_name: str, kind: str, payload: dict[str, Any]) -> None:
        ts, body = str(payload.get("time") or now_utc()), {"brain": brain_name, **payload}
        if self.use_live:
            if kind not in {"watch.started", "watch.stopped"}:
                line = render.format_watch_line(kind, {"time": ts, **body}, color=self.use_color).rstrip("\n")
                with self._lock:
                    self._recent.append(line)
                    sm = body.get("summary")
                    corpus_changed = kind == "watch.build" or (
                        kind == "watch.loop"
                        and isinstance(sm, Mapping)
                        and (
                            ("records" in sm and any(sm.get(k) for k in ("added", "updated", "removed")))
                            or ("notes" in sm and any(sm.get(k) for k in ("written", "removed")))
                        )
                    )
                    if corpus_changed:
                        self._corpus_cache = None
                        self._corpus_gen += 1
                self._render_dirty.set()
            return
        if self.use_text:
            self.write_out(render.format_watch_line(kind, {"time": ts, **body}, color=self.use_color).encode("utf-8"))
            return
        is_err = (
            body.get("ok") is False
            or body.get("status") == "failed"
            or kind == "watch.error"
            or (kind == "watch.daemon" and bool(body.get("error")))
        )
        self.write_out(models.log_line(kind, severity="ERROR" if is_err else "INFO", time_iso=ts, **body))

    def paint_live(self, cur_cfg: config.Config) -> None:
        now_m = time.monotonic()
        with self._lock:
            cached, snap_gen, recent_snap = self._corpus_cache, self._corpus_gen, list(self._recent)
        if cached is None or (now_m - cached[0]) >= CORPUS_CACHE_TTL:
            sw: list[str] = []
            c_probs: list[str] = []
            try:
                cnts, unb, stale_i = status.corpus_counts(self._store, cur_cfg, scale_warnings=sw, problems=c_probs)
                cached_tuple: tuple[dict[str, int], list[str], bool, list[str], list[str]] | None = (
                    cnts,
                    unb,
                    stale_i,
                    sw,
                    c_probs,
                )
                with self._lock:
                    if self._corpus_gen == snap_gen:
                        self._corpus_cache = (now_m, cached_tuple)
            except models.FAILURES:
                cached_tuple = None
        else:
            cached_tuple = cached[1]
        eff_p = cur_cfg.effective_pools()
        pool_lbl = ", ".join(f"{k}:{v}" for k, v in eff_p.items()) if len(eff_p) > 1 else f"{cur_cfg.concurrency}w"
        with suppress(*models.FAILURES):
            summary = status.status_summary(
                self._store, include_loops=True, cfg=cur_cfg, check_inside=False, cached_corpus=cached_tuple
            )
            summary.pop("inside_brain", None)
            cols, rows = shutil.get_terminal_size((100, 30)) if self.use_alt else (None, None)
            frame = render.format_live_screen(
                summary,
                recent=recent_snap,
                footer=f"Watching {cur_cfg.name} ({pool_lbl}) · Ctrl+C to stop",
                color=self.use_color,
                cols=cols,
                rows=rows,
            )
            self.write_out(render.paint_frame(frame, tty=self.use_alt))

    def paint_startup(self, cfg: config.Config) -> None:
        eff_pools = cfg.effective_pools()
        if self.use_live:
            if self.use_alt:
                self.write_out(render.ALT_ENTER)
            self.paint_live(cfg)
        elif self.use_text:
            with suppress(Error):
                st_txt = render.format_status_text(
                    status.status_summary(self._store, include_loops=True), color=self.use_color
                )
                pool_lbl = (
                    ", ".join(f"{k}:{v}" for k, v in eff_pools.items()) if len(eff_pools) > 1 else f"{cfg.concurrency}w"
                )
                self.write_out(f"{st_txt}Watching {cfg.name} ({pool_lbl}) — Ctrl+C to stop\n".encode())
        else:
            self.emit_event(
                cfg.name,
                "watch.started",
                {"ok": True, "concurrency": cfg.concurrency, "pools": eff_pools, "loops": len(cfg.loops)},
            )

    def paint_stopped(self, brain_name: str) -> None:
        if self.use_live:
            self.write_out(
                render.format_watch_line(
                    "watch.stopped", {"time": now_utc(), "brain": brain_name}, color=self.use_color
                ).encode("utf-8")
            )
        else:
            self.emit_event(brain_name, "watch.stopped", {"ok": True})
