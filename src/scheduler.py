"""Automation engine: one worker thread, explicit states, everything cancellable.

The engine owns all timing.  The UI only calls the public command methods
(thread-safe) and polls `snapshot()`; it never runs automation itself, so the
GUI thread is never blocked.

Rules enforced here:
* Exactly one worker thread exists; Start while running is a no-op.
* Countdowns only run while the RDP target is valid: in the foreground, or (in
  background mode, the default) anywhere as long as the session is connected.
  When it becomes unavailable they are cancelled; when it returns they restart
  from the full interval (or wait for the user, per the resume policy).
  Missed actions are never sent late.
* Keys are only ever sent with SendInput while the RDP window is the active window,
  and only at a short pause (no keyboard/mouse use for idle_guard_s, default 3 s).
  A switch that is due waits for the first such pause (checked every retry_s); being busy
  never restarts the whole countdown.
  RDP window inactive -> background mode: when a switch is due and you have paused,
  the RDP window is brought forward for a moment, the keys are sent, and the window
  you were using gets focus back (focus_borrow.py).  The RDP client ignores keys
  sent while it is in the background, so there is no way around the brief focus.
* The real pointer is only moved while it rests over the active RDP window;
  otherwise only the remote pointer is moved (posted messages).
* Pause/Stop cancel in-flight pointer glides and pending waits immediately.
* Manual pointer movement moves the pointer feature to MANUAL; only an explicit
  user command (Resume pointer / Resume / Start) re-arms the real-pointer glides.
* Auto-unlock (off by default): while running, the remote screen is checked for the
  Windows lock screen every lock_check_s whenever it can be seen without changing focus,
  and at every app switch (the moment the RDP window is in front).  A lock found is
  unlocked at your next pause, exactly like a due switch (unlock.py).  After a password
  that was not accepted it stops until the password is saved again; other failures back
  off (1, 2, 4 ... 30 minutes).
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections import deque
from dataclasses import dataclass, replace
from enum import Enum

from input_safety import SafetyGate
from keyboard_navigation import (
    CYCLE_APPS, PACING, REMOTE_APP_SWITCHES, SHUFFLE_APPS, SWITCH_SHORTCUTS, ActionResult, AppShuffler,
    KeyboardNavigator,
    chord_text, remote_app_keys, scroll_key_for,
)
from pointer_controller import ManualMovementMonitor, PointerController
from focus_borrow import Borrow, FocusBorrower
import unlock as ul
from lock_screen import LockView, View
from rdp_settings import HOOK_FULLSCREEN, HOOK_REMOTE, RdpKeyboardSettings, windows_keys_go_remote
from screen_watch import SwitchWatcher
from settings import Settings
from window_detection import (
    BACKGROUND, CLOSED, MINIMIZED, NOT_FOREGROUND, REPLACED, RdpWindow, TargetStatus, WindowInspector, status,
)

log = logging.getLogger(__name__)


class RunState(Enum):
    STOPPED = "stopped"
    RUNNING = "running"
    PAUSED = "paused"


class DisplayState(str, Enum):
    STOPPED = "Stopped"
    RUNNING = "Running"
    BACKGROUND = "Running in background"
    PAUSED = "Paused"
    UNAVAILABLE = "RDP Unavailable"


ACTIVE_STATES = (DisplayState.RUNNING, DisplayState.BACKGROUND, DisplayState.UNAVAILABLE)


class PointerState(str, Enum):
    OFF = "Off"
    IDLE = "Idle"
    ARMING = "Arming"
    ACTIVE = "Active"
    BACKGROUND = "Background"   # moving only the remote pointer (posted messages)
    SUSPENDED = "Suspended"
    MANUAL = "Manual control"
    FAULT = "Disabled (safety)"


@dataclass(frozen=True)
class EngineConfig:
    keyboard_enabled: bool = True
    interval_s: float = 13 * 60
    switch_shortcut: str = CYCLE_APPS
    app_count: int = 4
    scroll_key: str = "page"
    scroll_direction: str = "alternate"
    pointer_enabled: bool = True
    pointer_interval_s: float = 60
    pointer_range_px: int = 20
    resume_policy: str = "auto"
    key_timing: str = "normal"      # "normal" | "slow" (see keyboard_navigation.PACING)
    background_input: bool = True   # keep working while the RDP window is not the active window
    retry_s: float = 1.0            # a due switch waiting for your pause is re-checked this often
    idle_guard_s: float = 3.0       # switch only after this long without keyboard/mouse use (a short pause)
    pointer_rest_s: float = 3.0     # mouse must rest this long over the RDP window before arming
    action_gap_s: float = 0.5       # pause between the switch and the scroll action
    long_gap_s: float = 5.0         # a worker stall longer than this restarts countdowns
    unlock_enabled: bool = False    # unlock the remote PC's lock screen with the saved password
    lock_check_s: float = 30.0      # look for the remote lock screen this often (when it can be seen)
    unlock_retry_s: float = 60.0    # never two unlock attempts closer than this; doubles after failures

    @classmethod
    def from_settings(cls, s: Settings, **overrides) -> "EngineConfig":
        cfg = cls(
            keyboard_enabled=s.keyboard_enabled,
            interval_s=s.interval_minutes * 60.0,
            switch_shortcut=s.switch_shortcut,
            app_count=s.app_count,
            scroll_key=s.scroll_key,
            scroll_direction=s.scroll_direction,
            pointer_enabled=s.pointer_enabled,
            pointer_interval_s=float(s.pointer_interval_seconds),
            pointer_range_px=s.pointer_range_px,
            resume_policy=s.resume_policy,
            key_timing=s.key_timing,
            background_input=s.background_input,
            unlock_enabled=s.unlock_enabled,
        )
        return replace(cfg, **overrides) if overrides else cfg


@dataclass(frozen=True)
class LogEntry:
    when: float
    level: str
    message: str


@dataclass(frozen=True)
class Snapshot:
    state: DisplayState
    detail: str
    countdown_s: float | None
    keyboard_enabled: bool
    pointer_enabled: bool
    pointer_state: PointerState
    pointer_detail: str
    pointer_countdown_s: float | None
    target: RdpWindow | None
    target_status: TargetStatus | None
    cycles: int
    events: tuple[LogEntry, ...]
    switch_note: str = ""
    switch_waiting: bool = False   # the app switch is due and waits for a short pause in your typing/mouse use
    unlock_status: str = ""        # remote lock state / auto-unlock status, for the Unlock tab
    remote_locked: bool | None = None  # last verdict: True locked, False not locked, None unknown


_TERMINAL_TARGET_CODES = {CLOSED, REPLACED}
# Codes that background mode can work around (the session itself is fine, it is just not in front).
# A window on another virtual desktop is not one of them: bringing it forward would switch desktops.
_BACKGROUND_CODES = {NOT_FOREGROUND, MINIMIZED}
# A background switch that could not happen for one of these momentary reasons is retried soon.
_RETRY_SOON = {"held", "user_active", "focus_changed", "activate_failed", "locked", "screensaver"}
ACTIVATE_RETRY_S = 60.0
UNLOCK_BACKOFF_MAX_S = 30 * 60.0
_POINTER_POSTED_DETAIL = "Moving only the remote pointer — your mouse is never touched"


def fmt_age(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds} s" if seconds < 60 else f"{seconds // 60} min"


class AutomationEngine:
    def __init__(self, inspector: WindowInspector, gate: SafetyGate, keyboard: KeyboardNavigator,
                 pointer: PointerController, monitor: ManualMovementMonitor,
                 config: EngineConfig | None = None, clock=time.monotonic, cursor=None,
                 tick_s: float = 0.1, start_thread: bool = True, rdp_keys: RdpKeyboardSettings | None = None,
                 screen_watcher: SwitchWatcher | None = None, focus: FocusBorrower | None = None,
                 unlocker: ul.RemoteUnlocker | None = None):
        self.inspector = inspector
        self.unlocker = unlocker
        self.focus = focus or FocusBorrower(inspector)
        self.screen = screen_watcher or SwitchWatcher(inspector)
        self.rdp_keys = rdp_keys or RdpKeyboardSettings()
        # RDP windows where Alt+Tab was seen reaching the local computer: never use Alt+Tab there again.
        self._alt_tab_unsafe: set[int] = set()
        self._switch_note = ""
        self.gate = gate
        self.keyboard = keyboard
        self.pointer = pointer
        self.monitor = monitor
        self._clock = clock
        self._cursor = cursor or pointer._cursor
        self._tick_s = tick_s

        self._lock = threading.RLock()
        self._cfg = config or EngineConfig()
        self._target: RdpWindow | None = None
        self._run = RunState.STOPPED
        self._detail = "Select your RDP window, then press Start"
        self._unavailable = False
        self._needs_fresh = False
        self._kb_due: float | None = None
        self._ptr_state = PointerState.OFF if not self._cfg.pointer_enabled else PointerState.IDLE
        self._ptr_detail = ""
        self._ptr_due: float | None = None
        self._ptr_expected: tuple[int, int] | None = None
        self._target_status: TargetStatus | None = None
        self._scroll_down_next = True
        self._shuffler: AppShuffler | None = None
        self._cycles = 0
        self._events: deque[LogEntry] = deque(maxlen=200)
        self._cancel = threading.Event()
        self._cancel.set()
        self._wake = threading.Event()
        self._shutdown = threading.Event()
        self._last_step: float | None = None
        self._hook_failed = False
        self._test_until: float | None = None
        self._test_running = False
        self._test_cancel = threading.Event()
        self._background = False       # RDP window valid but not the active window (background mode)
        self._manual_hold = False      # you took the real pointer: stays MANUAL until you resume it
        self._last_fail_code = ""
        self._deferral_noted = False   # "app switch postponed" logged once per due switch
        self._switch_waiting = False   # a due switch is waiting for your pause
        # Auto-unlock
        self._lock_view: LockView | None = None   # last verdict about the remote screen
        self._lock_seen: float | None = None      # wall-clock time of that verdict (for "checked N s ago")
        self._lock_due: float | None = None       # next silent look for the lock screen
        self._unlock_pending = False              # the remote PC is locked: unlock at the next pause
        self._unlock_after = 0.0                  # no unlock attempt before this time
        self._unlock_failures = 0                 # consecutive failed attempts (backoff)
        self._unlock_note = ""                    # last unlock result, for the Unlock tab
        self._unlock_deferral_noted = False
        self._lock_episode_noted = False          # "locked but can't unlock" logged once per lock
        self._check_until: float | None = None    # "Check now" requested, waiting for a pause
        self._check_running = False
        self._check_cancel = threading.Event()

        self._thread: threading.Thread | None = None
        if start_thread:
            self._thread = threading.Thread(target=self._worker, name="rdpnexus-engine", daemon=True)
            self._thread.start()

    # ------------------------------------------------------------------ public API
    @property
    def config(self) -> EngineConfig:
        with self._lock:
            return self._cfg

    @property
    def target(self) -> RdpWindow | None:
        with self._lock:
            return self._target

    def set_target(self, target: RdpWindow | None) -> bool:
        with self._lock:
            if self._run == RunState.RUNNING:
                self._log("warning", "Pause or stop automation before changing the RDP window")
                return False
            self._target = target
            self._shuffler = None
            self._lock_view = self._lock_seen = None
            self._unlock_pending = False
            if self.unlocker is not None:
                self.unlocker.watcher.forget()
            self.pointer.reset_anchor()
            if target is not None:
                self._log("info", f"Target selected: {target.label()} ({target.kind})")
                if self._run == RunState.STOPPED:
                    self._detail = "Ready — press Start, then click into the RDP window"
            self._wake.set()
            return True

    def set_config(self, cfg: EngineConfig) -> None:
        with self._lock:
            old, self._cfg = self._cfg, cfg
            now = self._clock()
            running_ok = self._run == RunState.RUNNING and not self._unavailable and not self._needs_fresh
            if (cfg.app_count, cfg.switch_shortcut) != (old.app_count, old.switch_shortcut):
                self._shuffler = None
            if cfg.keyboard_enabled != old.keyboard_enabled or cfg.interval_s != old.interval_s:
                self._kb_due = now + cfg.interval_s if (running_ok and cfg.keyboard_enabled) else None
                if cfg.keyboard_enabled != old.keyboard_enabled:
                    self._log("info", f"Keyboard navigation {'enabled' if cfg.keyboard_enabled else 'disabled'}")
            if cfg.pointer_enabled != old.pointer_enabled:
                if cfg.pointer_enabled:
                    self._ptr_state = PointerState.ARMING if self._run == RunState.RUNNING else PointerState.IDLE
                    self._hook_failed = False
                else:
                    self._set_pointer(PointerState.OFF, "")
                self._log("info", f"Pointer movement {'enabled' if cfg.pointer_enabled else 'disabled'}")
            elif cfg.pointer_interval_s != old.pointer_interval_s and self._ptr_due is not None:
                self._ptr_due = now + cfg.pointer_interval_s
            if cfg.unlock_enabled != old.unlock_enabled:
                self._lock_due = None
                self._unlock_pending = False
                self._unlock_failures = 0
                self._unlock_after = 0.0
                self._lock_episode_noted = False
                if self.unlocker is not None:
                    self.unlocker.watcher.forget()
                self._log("info", f"Auto-unlock {'switched on' if cfg.unlock_enabled else 'switched off'}")
        self._wake.set()

    def start(self) -> bool:
        with self._lock:
            if self._run == RunState.RUNNING:
                self._log("info", "Already running")
                return True
            if self._target is None:
                self._detail = "Select your RDP window first"
                self._log("warning", self._detail)
                return False
            st = self.inspector.check(self._target, require_foreground=False,
                                      allow_background=self._cfg.background_input)
            if not st.ok:
                self._detail = f"Cannot start: {st.message}"
                self._log("warning", self._detail)
                return False
            self._begin_running("Automation started")
            self._shuffler = None
            self._scroll_down_next = True
        self._wake.set()
        return True

    def pause(self) -> None:
        with self._lock:
            self._cancel_test()
            if self._run != RunState.RUNNING:
                return
            self._cancel.set()
            self._run = RunState.PAUSED
            self._kb_due = None
            self._unavailable = False
            if self._ptr_state not in (PointerState.OFF,):
                self._set_pointer(PointerState.IDLE, "")
            self._detail = "Paused — no automated input until you press Resume"
            self._log("info", "Paused")
        self._wake.set()

    def resume(self) -> None:
        with self._lock:
            if self._run != RunState.PAUSED:
                return
            self._begin_running("Resumed")
        self._wake.set()

    def stop(self) -> None:
        with self._lock:
            self._cancel.set()
            self._cancel_test()
            if self._run != RunState.STOPPED:
                self._log("info", "Stopped")
            self._run = RunState.STOPPED
            self._kb_due = None
            self._unavailable = False
            self._needs_fresh = False
            self._manual_hold = False
            self._switch_waiting = False
            self._set_pointer(PointerState.OFF if not self._cfg.pointer_enabled else PointerState.IDLE, "")
            self._detail = "Stopped"
        self._wake.set()

    def resume_pointer(self) -> None:
        with self._lock:
            if not self._cfg.pointer_enabled:
                return
            self._manual_hold = False
            if self._ptr_state in (PointerState.MANUAL, PointerState.FAULT, PointerState.IDLE):
                self._hook_failed = False
                if self._run == RunState.RUNNING:
                    self._set_pointer(PointerState.ARMING, "Rest the mouse over the RDP window to arm")
                    self._log("info", "Pointer movement resumed by you; arming")
                else:
                    self._set_pointer(PointerState.IDLE, "")
        self._wake.set()

    TEST_TIMEOUT_S = 15.0
    TEST_REST_S = 1.5

    def test_now(self) -> bool:
        """Run one switch + scroll as soon as the RDP window is active and the user
        keeps still.  Works in any state and does not start automation."""
        with self._lock:
            if self._target is None:
                self._detail = "Select your RDP window first"
                self._log("warning", self._detail)
                return False
            self._test_cancel = threading.Event()
            self._test_until = self._clock() + self.TEST_TIMEOUT_S
            if self._cfg.background_input:
                self._detail = "Test: keep still — the RDP window comes forward for a moment…"
                self._log("info", "Test requested: keep still; the RDP window will come forward for a moment")
            else:
                self._detail = "Test: click inside the RDP window, then keep still…"
                self._log("info", "Test requested: click inside the RDP window and keep still")
        self._wake.set()
        return True

    @property
    def testing(self) -> bool:
        """True from Test now until its keys have been sent (or it was cancelled)."""
        return self._test_until is not None or self._test_running

    CHECK_TIMEOUT_S = 15.0

    def check_lock_now(self) -> bool:
        """Look at the remote screen as soon as you keep still (bringing the RDP window forward for a
        moment if needed), report what it shows and, if it is locked and auto-unlock is on, unlock it.
        Works in any state, like Test now."""
        with self._lock:
            if self._target is None:
                self._detail = "Select your RDP window first"
                self._log("warning", self._detail)
                return False
            self._check_cancel = threading.Event()
            self._check_until = self._clock() + self.CHECK_TIMEOUT_S
            self._detail = "Checking the remote screen: keep still for a moment…"
            self._log("info", "Lock check requested: keep still for a moment")
        self._wake.set()
        return True

    @property
    def checking(self) -> bool:
        return self._check_until is not None or self._check_running

    def unlock_password_changed(self) -> None:
        """A password was saved or forgotten: forget earlier failures and allow attempts again."""
        with self._lock:
            if self.unlocker is not None:
                self.unlocker.reset()
            self._unlock_failures = 0
            self._unlock_after = 0.0
            self._unlock_note = ""
            self._lock_episode_noted = False
            self._lock_due = None
        self._wake.set()

    def snapshot(self) -> Snapshot:
        with self._lock:
            now = self._clock()
            if self._run == RunState.STOPPED:
                state = DisplayState.STOPPED
            elif self._run == RunState.PAUSED:
                state = DisplayState.PAUSED
            elif self._unavailable:
                state = DisplayState.UNAVAILABLE
            elif self._background:
                state = DisplayState.BACKGROUND
            else:
                state = DisplayState.RUNNING
            return Snapshot(
                state=state,
                detail=self._detail,
                countdown_s=max(0.0, self._kb_due - now) if self._kb_due is not None else None,
                keyboard_enabled=self._cfg.keyboard_enabled,
                pointer_enabled=self._cfg.pointer_enabled,
                pointer_state=self._ptr_state,
                pointer_detail=self._ptr_detail,
                pointer_countdown_s=(max(0.0, self._ptr_due - now)
                                     if self._ptr_due is not None
                                     and self._ptr_state in (PointerState.ACTIVE, PointerState.BACKGROUND)
                                     else None),
                target=self._target,
                target_status=self._target_status,
                cycles=self._cycles,
                events=tuple(list(self._events)[-40:]),
                switch_note=self._switch_note,
                switch_waiting=self._switch_waiting and self._run == RunState.RUNNING and not self._unavailable,
                unlock_status=self._unlock_status(),
                remote_locked=None if self._lock_view is None or self._lock_view.view == View.UNKNOWN
                else self._lock_view.locked,
            )

    def _unlock_status(self) -> str:
        """One line about the remote lock state for the Unlock tab (cheap: called by the UI poll)."""
        u = self.unlocker
        if u is None:
            return "Not available in this build"
        if not self._cfg.unlock_enabled:
            return "Off"
        if not u.has_password():
            return "Save the remote PC's password below to use auto-unlock"
        if u.blocked:
            return f"Stopped: {u.blocked}. Save the password again to retry."
        v = self._lock_view
        age = f" · checked {fmt_age(time.time() - self._lock_seen)} ago" if self._lock_seen else ""
        note = f" — {self._unlock_note}" if self._unlock_note else ""
        if self._run != RunState.RUNNING:
            base = "Watches the remote screen while automation runs (Start)"
        elif v is None:
            base = "Watching: checks while the RDP window is visible and at each app switch"
        elif v.locked and self._unlock_pending:
            base = f"Locked ({v.describe()}): unlocking at your next pause"
        elif v.locked:
            base = f"Locked ({v.describe()}){age}"
        else:
            base = f"Not locked{age}"
        return base + note

    def shutdown(self) -> None:
        self.stop()
        self._shutdown.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(3.0)
        self.monitor.stop()

    # ------------------------------------------------------------------ internals
    def _log(self, level: str, message: str) -> None:
        self._events.append(LogEntry(time.time(), level, message))
        getattr(log, level if level in ("info", "warning", "error") else "info")(message)

    def _cancel_test(self) -> None:
        self._test_cancel.set()
        self._check_cancel.set()
        if self._test_until is not None:
            self._test_until = None
            self._log("info", "Test cancelled")
        if self._check_until is not None:
            self._check_until = None
            self._log("info", "Lock check cancelled")

    def _begin_running(self, message: str) -> None:
        self._cancel = threading.Event()
        self._run = RunState.RUNNING
        self._unavailable = False
        self._needs_fresh = True
        self._kb_due = None
        self._hook_failed = False
        self._manual_hold = False
        self._background = False
        self._deferral_noted = False
        self._switch_waiting = False
        self._lock_due = None
        self._unlock_pending = False
        self._unlock_after = 0.0
        self._unlock_failures = 0
        self._unlock_deferral_noted = False
        if self._cfg.pointer_enabled:
            self._set_pointer(PointerState.ARMING, "Rest the mouse over the RDP window to arm")
        self._detail = "Waiting for the RDP window to become active…"
        self._log("info", message)

    def _set_pointer(self, state: PointerState, detail: str) -> None:
        if state in (PointerState.ACTIVE, PointerState.SUSPENDED) and self._ptr_state in (
                PointerState.ACTIVE, PointerState.SUSPENDED):
            pass  # keep the hook armed while merely suspended
        elif state != PointerState.ACTIVE:
            self.monitor.disarm()
        if state not in (PointerState.ACTIVE, PointerState.SUSPENDED):
            self._ptr_expected = None
        if state != PointerState.ACTIVE:
            self._ptr_due = None
        self._ptr_state = state
        self._ptr_detail = detail

    def _worker(self) -> None:
        while not self._shutdown.is_set():
            try:
                self.step()
            except Exception:  # fail closed: any unexpected error stops automation
                log.exception("Engine error")
                with self._lock:
                    self._cancel.set()
                    self._run = RunState.STOPPED
                    self._kb_due = None
                    self._set_pointer(PointerState.IDLE if self._cfg.pointer_enabled else PointerState.OFF, "")
                    self._detail = "Stopped after an internal error (details in the log file)"
                    self._log("error", self._detail)
            self._wake.wait(self._tick_s)
            self._wake.clear()

    def step(self) -> None:
        """One scheduler tick.  Called by the worker thread (or directly by tests)."""
        try:
            self._step()
        finally:
            # Measured from the end of a tick: the work inside one (reading the remote screen,
            # an unlock) is never taken for a stall, only time lost between ticks (sleep).
            self._last_step = self._clock()

    def _step(self) -> None:
        now = self._clock()
        gap = 0.0 if self._last_step is None else now - self._last_step
        self.gate.observe()

        with self._lock:
            run, cfg, target = self._run, self._cfg, self._target
        st = self._target_status_for(target, cfg)
        background = st is not None and st.code == BACKGROUND
        note = ""
        if target is not None and cfg.switch_shortcut in REMOTE_APP_SWITCHES and st is not None \
                and st.code not in _TERMINAL_TARGET_CODES:
            keys, why = self._remote_switch(target, cfg.switch_shortcut)
            note = f"App switching: {chord_text(keys)} ({why})"
        with self._lock:
            self._target_status = st
            self._switch_note = note
        self._manage_hook(run, cfg)
        if self._test_until is not None:
            self._run_test(target, cfg, st)
        if self._check_until is not None:
            self._run_lock_check(target, cfg, st)
        if run != RunState.RUNNING:
            return

        if gap > cfg.long_gap_s:
            with self._lock:
                self._needs_fresh = True
                self._log("info", f"Detected a {gap:.0f} s pause in timing (sleep or heavy load); "
                                  "countdowns restarted, no missed actions sent")

        if st is not None and st.code in _TERMINAL_TARGET_CODES:
            with self._lock:
                self._cancel.set()
                self._run = RunState.STOPPED
                self._kb_due = None
                self._set_pointer(PointerState.IDLE if cfg.pointer_enabled else PointerState.OFF, "")
                self._detail = f"{st.message} — automation stopped. Select the RDP window again."
                self._log("warning", self._detail)
            return

        if st is None or not st.ok:
            reason = st.message if st is not None else "No RDP window selected"
        else:
            session = self.gate.session_verdict()
            reason = None if session.ok else session.message
        if reason is not None:
            self._enter_unavailable(reason)
            self._detect_manual()
            return
        if self._unavailable and not self._leave_unavailable(cfg):
            return
        if self._needs_fresh:
            self._fresh_start(cfg, background)
        self._note_mode(background)

        self._detect_manual()
        if self._lock_tick(target, cfg, background):
            return  # an unlock ran (or is waiting for your pause) this tick: nothing else is sent
        if cfg.keyboard_enabled and self._kb_due is not None and self._clock() >= self._kb_due:
            self._keyboard_cycle(target, cfg, background=background)
        self._pointer_tick(target, cfg, background)

    # -- availability --------------------------------------------------------------
    def _target_status_for(self, target: RdpWindow | None, cfg: EngineConfig) -> TargetStatus | None:
        """Foreground check first; in background mode a connected-but-inactive window is BACKGROUND."""
        if target is None:
            return None
        st = self.inspector.check(target, require_foreground=True)
        if cfg.background_input and st.code in _BACKGROUND_CODES:
            bg = self.inspector.check(target, require_foreground=False, allow_background=True)
            return status(BACKGROUND) if bg.ok else bg
        return st

    def _note_mode(self, background: bool) -> None:
        with self._lock:
            if background == self._background:
                return
            self._background = background
            if background:
                self._detail = "Running in the background"
                self._log("info", "RDP window is in the background: app switches will bring it forward for "
                                  "a moment once you pause, then return you to your window")
            else:
                self._detail = "Running"
                self._log("info", "RDP window is the active window: using normal input")
    def _enter_unavailable(self, reason: str) -> None:
        with self._lock:
            if not self._unavailable:
                self._unavailable = True
                self._kb_due = None
                if self._ptr_state in (PointerState.ACTIVE, PointerState.ARMING, PointerState.BACKGROUND):
                    self._set_pointer(PointerState.SUSPENDED, reason)
                self._log("warning", f"Automation suspended: {reason}")
            self._detail = reason

    def _leave_unavailable(self, cfg: EngineConfig) -> bool:
        with self._lock:
            self._unavailable = False
            if cfg.resume_policy == "manual":
                self._cancel.set()
                self._run = RunState.PAUSED
                if self._ptr_state != PointerState.OFF:
                    self._set_pointer(PointerState.IDLE, "")
                self._detail = "RDP window is available again — press Resume to continue"
                self._log("info", self._detail)
                return False
            self._needs_fresh = True
            self._log("info", "RDP window is active again — countdown restarted (missed actions are not sent)")
            return True

    def _fresh_start(self, cfg: EngineConfig, background: bool = False) -> None:
        with self._lock:
            now = self._clock()
            self._needs_fresh = False
            self._switch_waiting = False
            self._deferral_noted = False
            self._kb_due = now + cfg.interval_s if cfg.keyboard_enabled else None
            if cfg.pointer_enabled and self._ptr_state in (PointerState.SUSPENDED, PointerState.IDLE,
                                                           PointerState.ARMING, PointerState.ACTIVE,
                                                           PointerState.BACKGROUND):
                self._set_pointer(PointerState.ARMING, "Rest the mouse over the RDP window to arm")
            self._detail = "Running in the background" if background else "Running"

    # -- hook / manual detection ---------------------------------------------------------
    def _manage_hook(self, run: RunState, cfg: EngineConfig) -> None:
        wanted = run == RunState.RUNNING and cfg.pointer_enabled and not self._hook_failed
        if wanted and not self.monitor.running:
            if not self.monitor.start():
                with self._lock:
                    self._hook_failed = True
                    msg = f"Manual-movement detection unavailable ({self.monitor.install_error or 'hook failed'}); " \
                          "pointer movement disabled for safety"
                    self._set_pointer(PointerState.FAULT, msg)
                    self._log("error", msg)
        elif not wanted and self.monitor.running:
            self.monitor.stop()

    def _detect_manual(self) -> None:
        with self._lock:
            if self._ptr_state not in (PointerState.ACTIVE, PointerState.SUSPENDED) or not self.monitor.armed:
                return
            reason = self.monitor.reason if self.monitor.triggered else ""
            if not reason and self._ptr_expected is not None:
                try:
                    pos = self._cursor()
                except OSError:
                    pos = None
                if pos is not None and math.dist(pos, self._ptr_expected) > 2:
                    reason = "pointer position changed"
            if reason:
                self._go_manual(reason)

    def _go_manual(self, reason: str) -> None:
        self.gate.mark_user_activity()
        self._manual_hold = True
        self._set_pointer(PointerState.MANUAL,
                          f"You took control ({reason}) — pointer movement paused until you resume it")
        self._log("info", f"Manual pointer control detected ({reason}); pointer movement paused")

    # -- keyboard -------------------------------------------------------------------------
    def _shuffler_for(self, cfg: EngineConfig) -> AppShuffler:
        if self._shuffler is None or self._shuffler.count != cfg.app_count:
            self._shuffler = AppShuffler(cfg.app_count)
        return self._shuffler

    def _run_test(self, target: RdpWindow | None, cfg: EngineConfig, st: TargetStatus | None) -> None:
        with self._lock:
            if self._test_until is None:
                return
            if self._clock() > self._test_until:
                self._test_until = None
                self._detail = "Test cancelled: the RDP window was not active within 15 s"
                self._log("warning", self._detail)
                return
        if st is None or not st.ok:
            with self._lock:
                self._detail = f"Test waiting: {st.message if st else 'no RDP window selected'}"
            return
        session = self.gate.session_verdict()
        if not session.ok:
            with self._lock:
                self._detail = f"Test waiting: {session.message}"
            return
        background = st.code == BACKGROUND
        since = self.gate.seconds_since_user_activity()
        if since is not None and since < self.TEST_REST_S:
            with self._lock:
                self._detail = "Test: keep still for a moment…"
            return
        switch = SWITCH_SHORTCUTS.get(cfg.switch_shortcut, SWITCH_SHORTCUTS["off"])
        with self._lock:
            self._test_until = None
            if not switch.keys and cfg.scroll_key == "off":
                self._detail = "Nothing to test: switching and scrolling are both off"
                self._log("warning", self._detail)
                return
            self._test_running = True
            cancel = self._test_cancel
            self._log("info", "Test running")
        try:
            sent = self._keyboard_cycle(target, replace(cfg, idle_guard_s=1.0), cancel, background=background)
        finally:
            with self._lock:
                self._test_running = False
        with self._lock:
            self._log("info" if sent else "warning", "Test finished" if sent else "Test sent nothing (see above)")

    def _remote_switch(self, target: RdpWindow, switch_id: str) -> tuple[tuple[str, ...], str]:
        """Pick the app-switch keys the RDP client will actually forward to the remote session."""
        info = self.rdp_keys.lookup(target.pid, target.process_name)
        fullscreen = self.inspector.is_fullscreen(target)
        remote = windows_keys_go_remote(info.mode, fullscreen) and target.hwnd not in self._alt_tab_unsafe
        if remote:
            why = ("full-screen RDP passes Alt+Tab to the remote PC" if info.mode == HOOK_FULLSCREEN
                   else "RDP set to apply Windows key combinations on the remote computer")
        elif target.hwnd in self._alt_tab_unsafe:
            why = "Alt+Tab reached this computer earlier, so Alt+Page Up is used"
        elif info.mode == HOOK_REMOTE or info.mode == HOOK_FULLSCREEN:
            why = "windowed RDP: Alt+Page Up is its remote Alt+Tab"
        else:
            why = "RDP keeps Windows key combinations on this computer: Alt+Page Up is its remote Alt+Tab"
        return remote_app_keys(switch_id, remote), why

    def _keyboard_cycle(self, target: RdpWindow, cfg: EngineConfig, cancel: threading.Event | None = None,
                        background: bool = False) -> bool:
        """One switch + one scroll.

        RDP window in front: switch, wait until the new app is on screen, then scroll it.
        Background mode: once you have left the keyboard and mouse alone for idle_guard_s, the RDP
        window is brought forward, the app showing now is scrolled and then the switch is sent with no
        waiting (so the window is in front for well under a second), and the window you were using gets
        focus back.  The keys always go through the normal foreground path with its per-key checks.
        """
        cancel = cancel or self._cancel
        pacing = PACING.get(cfg.key_timing, PACING["normal"])
        switch = SWITCH_SHORTCUTS.get(cfg.switch_shortcut, SWITCH_SHORTCUTS["off"])
        scrolling = cfg.scroll_key != "off"
        sent_any = False
        self._last_fail_code = ""
        borrow: Borrow | None = None
        shot = None
        suspend = not background  # a focus change during a borrowed moment just postpones the switch
        try:
            if cancel.is_set() or not self._ready_to_switch(cfg):
                return sent_any
            if background:
                borrow = self._bring_forward(target)
                if borrow is None:
                    return sent_any
                # Picture the remote screen now (a few ms) and read it once your window is back, so
                # the RDP window stays in front no longer than before.  A lock seen there is unlocked
                # at your next pause; the switch keys meanwhile do nothing on a lock screen.
                shot = self._capture_for_lock(target, cfg)
            elif self._unlock_first(target, cfg, cancel):
                return sent_any  # the remote PC was locked: no switch/scroll into the lock screen
            area = before = None
            if not background and switch.keys and scrolling:
                # Remember the screen so we can tell when the switched-to app has appeared.
                area = self.inspector.input_area(target)
                before = self.screen.snapshot(area)
            for step in (("scroll", "switch") if background else ("switch", "scroll")):
                if cancel.is_set():
                    return sent_any
                if step == "switch":
                    if not switch.keys:
                        continue
                    r = self._send_switch(target, cfg, switch, pacing, cancel)
                else:
                    if not scrolling:
                        continue
                    if sent_any and not background:
                        # Scroll the app we switched to, not the old one: wait until it has appeared.
                        seen, waited = self.screen.wait_for_switch(area, before, cancel)
                        if cancel.is_set():
                            return sent_any
                        with self._lock:
                            self._log("info", f"New app appeared after {waited:.1f} s; scrolling it now" if seen
                                      else f"No visible change after {waited:.1f} s; scrolling anyway")
                    r = self._send_scroll(target, cfg, pacing, cancel)
                if not self._record(r, suspend):
                    return sent_any
                sent_any = True
                if step == "scroll" and cfg.scroll_direction == "alternate":
                    self._scroll_down_next = not self._scroll_down_next
        finally:
            if borrow is not None:
                self.focus.give_back(target, borrow)
                with self._lock:
                    self._log("info", "Gave focus back to the window you were using")
            if shot is not None:
                self._lock_from_capture(target, cfg, shot)
            with self._lock:
                if self._run == RunState.RUNNING and not self._unavailable and cfg.keyboard_enabled:
                    now = self._clock()
                    code = self._last_fail_code
                    if not sent_any and code in _RETRY_SOON:  # you were busy: try again at your next pause
                        delay = ACTIVATE_RETRY_S if code == "activate_failed" else cfg.retry_s
                    else:
                        delay = cfg.interval_s
                    self._kb_due = now + delay
                    if self._ptr_due is not None and self._ptr_due < now + 2:
                        self._ptr_due = now + 2  # keep pointer moves clear of key presses
                if sent_any:
                    self._cycles += 1
                    self._deferral_noted = False
                    self._switch_waiting = False
        return sent_any

    def _send_switch(self, target: RdpWindow, cfg: EngineConfig, switch, pacing, cancel) -> ActionResult:
        keys, why = switch.keys, ""
        if switch.id in REMOTE_APP_SWITCHES:
            keys, why = self._remote_switch(target, switch.id)
        steps = 1
        shuffler = self._shuffler_for(cfg) if switch.id == SHUFFLE_APPS else None
        if shuffler is not None:
            _app, steps = shuffler.peek()
        r = self.keyboard.send_chord(target, keys, cfg.idle_guard_s, repeat=steps, pacing=pacing, cancel=cancel)
        if r.ok and switch.id in REMOTE_APP_SWITCHES:
            if shuffler is not None:
                shuffler.commit()
            took = r.message.rsplit(" over ", 1)[-1] if " over " in r.message else ""
            order = (f"; shuffled order of {cfg.app_count}" if shuffler is not None else
                     "; cycling through all open apps" if switch.id in (CYCLE_APPS, "alt_pagedown") else "")
            return ActionResult(True, "ok", f"Switched remote app with {chord_text(keys, steps)}"
                                            f"{' over ' + took if took else ''} ({why}{order})")
        if r.code == "focus_changed" and "tab" in keys and "alt" in keys:
            # Alt+Tab may have reached the local computer: never use it for this window again.
            self._alt_tab_unsafe.add(target.hwnd)
            return ActionResult(False, r.code, r.message + " — Alt+Tab may have reached this computer, so "
                                                           "this RDP window will use Alt+Page Up from now on")
        return r

    def _send_scroll(self, target: RdpWindow, cfg: EngineConfig, pacing, cancel) -> ActionResult:
        down = self._scroll_down_next if cfg.scroll_direction == "alternate" else cfg.scroll_direction == "down"
        if cfg.scroll_key == "wheel":
            return self.pointer.wheel(target, down, cfg.idle_guard_s)
        return self.keyboard.send_chord(target, (scroll_key_for(cfg.scroll_key, down),), cfg.idle_guard_s,
                                        pacing=pacing, cancel=cancel)

    def _ready_to_switch(self, cfg: EngineConfig, purpose: str = "switch") -> bool:
        """A due switch (or unlock) waits for a short pause: no key or button held, no keyboard/mouse
        use for idle_guard_s, and the PC unlocked.  Otherwise it is postponed and re-checked every retry_s."""
        held = self.gate.held_keys() + self.gate.held_buttons()
        if held:
            return self._defer("held", f"waiting until you release {', '.join(held)}", purpose)
        self.gate.observe()
        if self.gate.user_active_within(cfg.idle_guard_s):
            return self._defer("user_active", f"waiting for a {cfg.idle_guard_s:g}-second pause in your "
                                              "typing and mouse use", purpose)
        session = self.gate.session_verdict()
        if not session.ok:
            return self._defer(session.code, session.message, purpose)
        return True

    def _bring_forward(self, target: RdpWindow, purpose: str = "switch") -> Borrow | None:
        """Background mode: make the RDP window the active window for a moment."""
        marker = self.gate.activity_marker()
        borrow = self.focus.bring_forward(target)
        if not borrow.ok:
            self._defer("activate_failed", f"{borrow.message}; trying again in a minute", purpose)
            return None  # never send keys unless the RDP window really is in front
        # The RDP client injects a couple of key events as it gets focus: that is not you typing.
        self.gate.absorb_input_since(marker)
        with self._lock:
            self._log("info", "Brought the RDP window forward for a moment to "
                              f"{'switch apps' if purpose == 'switch' else 'unlock the remote PC'}")
        return borrow

    def _defer(self, code: str, why: str, purpose: str = "switch") -> bool:
        with self._lock:
            self._last_fail_code = code
            if purpose == "switch":
                self._switch_waiting = True
                self._detail = f"App switch due: {why}"
                if not self._deferral_noted:
                    self._deferral_noted = True
                    self._log("info", f"App switch due, {why}")
            else:
                self._detail = f"Unlock due: {why}"
                if not self._unlock_deferral_noted:
                    self._unlock_deferral_noted = True
                    self._log("info", f"Unlock due, {why}")
        return False

    # -- auto-unlock ----------------------------------------------------------------------------
    def _unlock_ready(self, cfg: EngineConfig) -> bool:
        return cfg.unlock_enabled and self.unlocker is not None and self.unlocker.available

    def _unlock_blocker(self, target: RdpWindow) -> str | None:
        """Why an unlock can't be attempted at all right now (None when it can)."""
        u = self.unlocker
        if u is None:
            return "auto-unlock is not available"
        if not u.available:
            return u.problem or "Windows text recognition is not available"
        if u.blocked:
            return f"auto-unlock stopped: {u.blocked}. Save the password again to retry"
        return u.check_password(target)

    def _note_lock(self, view: LockView) -> None:
        with self._lock:
            if view.view == View.UNKNOWN:
                return
            self._lock_view = view
            self._lock_seen = time.time()
            if not view.locked:
                self._lock_episode_noted = False
                if self._unlock_failures:  # back to normal: a new lock gets a prompt attempt again
                    self._unlock_failures = 0
                    self._unlock_after = min(self._unlock_after, self._clock() + self._cfg.unlock_retry_s)

    def _lock_tick(self, target: RdpWindow, cfg: EngineConfig, background: bool) -> bool:
        """Look for the remote lock screen now and then; unlock a lock found at your next pause.
        True when this tick was spent on an unlock (attempted, or waiting for your pause)."""
        if not self._unlock_ready(cfg):
            return False
        now = self._clock()
        with self._lock:
            pending = self._unlock_pending
        if pending:
            if now < self._unlock_after:
                return False
            self._unlock_cycle(target, cfg, background)
            return True
        if self._lock_due is not None and now < self._lock_due:
            return False
        self._lock_due = now + cfg.lock_check_s
        view = self.unlocker.watcher.look_silently(target)
        if view is None:
            return False  # can't be seen without bringing it forward: checked at the next app switch
        self._note_lock(view)
        if not view.locked:
            return False
        blocker = self._unlock_blocker(target)
        with self._lock:
            if blocker is None:
                self._unlock_pending = True
                self._unlock_deferral_noted = False
                self._log("info", f"The remote PC is locked ({view.describe()}): unlocking it at your next pause")
            elif not self._lock_episode_noted:
                self._lock_episode_noted = True
                self._log("warning", f"The remote PC is locked ({view.describe()}), but {blocker}")
        return False

    def _unlock_first(self, target: RdpWindow, cfg: EngineConfig, cancel: threading.Event) -> bool:
        """At an app switch, with the RDP window in front: if the remote PC is locked, unlock it
        instead of switching.  True when it was locked."""
        if not self._unlock_ready(cfg):
            return False
        view = self.unlocker.watcher.look(target)
        self._note_lock(view)
        if not view.locked:
            return False
        blocker = self._unlock_blocker(target)
        if blocker is not None:
            with self._lock:
                if not self._lock_episode_noted:
                    self._lock_episode_noted = True
                    self._log("warning", f"The remote PC is locked ({view.describe()}), but {blocker}; "
                                         "app switches wait until it is unlocked")
            return True
        with self._lock:
            self._detail = "Unlocking the remote PC — keep still…"
            self._log("info", f"The remote PC is locked ({view.describe()}): unlocking it")
        self._after_unlock(self.unlocker.run(target, cfg.idle_guard_s, cancel), cfg)
        return True

    def _capture_for_lock(self, target: RdpWindow, cfg: EngineConfig):
        """Background app switch, RDP window just brought forward: a picture of the remote screen to
        read once your window is back (None when auto-unlock isn't looking)."""
        if not self._unlock_ready(cfg):
            return None
        try:
            return self.unlocker.watcher.capture_front(target)
        except Exception:
            return None

    def _lock_from_capture(self, target: RdpWindow, cfg: EngineConfig, shot) -> None:
        """Read the picture taken at a background app switch; a lock found there is unlocked at your
        next pause (by _lock_tick), like one found by the regular check."""
        try:
            view = self.unlocker.watcher.judge(shot)
        except Exception as exc:  # never let reading the screen break app switching
            with self._lock:
                self._log("warning", f"Could not read the remote screen: {exc}")
            return
        self._note_lock(view)
        if not view.locked:
            return
        blocker = self._unlock_blocker(target)
        with self._lock:
            if blocker is None:
                if not self._unlock_pending:
                    self._unlock_pending = True
                    self._unlock_deferral_noted = False
                    self._log("info", f"The remote PC is locked ({view.describe()}): unlocking it at your next pause")
            elif not self._lock_episode_noted:
                self._lock_episode_noted = True
                self._log("warning", f"The remote PC is locked ({view.describe()}), but {blocker}")

    def _unlock_cycle(self, target: RdpWindow, cfg: EngineConfig, background: bool) -> None:
        """A lock was found: at your next pause bring the RDP window forward (if needed) and unlock."""
        blocker = self._unlock_blocker(target)
        if blocker is not None:
            with self._lock:
                self._unlock_pending = False
                self._log("warning", f"Not unlocking: {blocker}")
            return
        if not self._ready_to_switch(cfg, purpose="unlock"):
            return  # re-checked next tick
        with self._lock:
            cancel = self._cancel
        borrow = None
        try:
            if background:
                borrow = self._bring_forward(target, purpose="unlock")
                if borrow is None:
                    with self._lock:
                        self._unlock_after = self._clock() + ACTIVATE_RETRY_S
                    return
            with self._lock:
                self._detail = "Unlocking the remote PC — keep still…"
            outcome = self.unlocker.run(target, cfg.idle_guard_s, cancel)
        finally:
            if borrow is not None:
                self.focus.give_back(target, borrow)
                with self._lock:
                    self._log("info", "Gave focus back to the window you were using")
        self._after_unlock(outcome, cfg)

    def _after_unlock(self, outcome: ul.UnlockOutcome, cfg: EngineConfig) -> None:
        with self._lock:
            now = self._clock()
            stamp = time.strftime("%H:%M")
            self._unlock_deferral_noted = False
            self._unlock_pending = False
            code = outcome.code
            if code == ul.UNLOCKED:
                self._unlock_failures = 0
                self._unlock_after = now + cfg.unlock_retry_s
                self._unlock_note = f"last unlocked at {stamp}"
                self._lock_view, self._lock_seen = LockView(View.UNLOCKED, "unlocked"), time.time()
                self._lock_episode_noted = False
                if self._run == RunState.RUNNING and cfg.keyboard_enabled and self._kb_due is not None:
                    self._kb_due = now + cfg.interval_s  # typing the password was activity: fresh countdown
                self._detail = "Unlocked the remote PC"
            elif code == ul.NOT_LOCKED:
                self._unlock_failures = 0
                self._lock_view, self._lock_seen = LockView(View.UNLOCKED, outcome.message), time.time()
            elif code == ul.INTERRUPTED:
                self._unlock_pending = self._run == RunState.RUNNING  # try again at your next pause
                self._unlock_after = now + cfg.retry_s
                self._detail = outcome.message
            elif self.unlocker is not None and self.unlocker.blocked:
                self._unlock_note = f"stopped at {stamp}"
                self._detail = "Auto-unlock stopped: the password was not accepted"
            else:
                self._unlock_failures += 1
                delay = min(cfg.unlock_retry_s * 2 ** (self._unlock_failures - 1), UNLOCK_BACKOFF_MAX_S)
                self._unlock_after = now + delay
                self._unlock_note = f"couldn't unlock at {stamp}; next try in {fmt_age(delay)} or later"
                self._detail = outcome.message
            self._log("info" if outcome.ok else "warning", outcome.message)

    def _run_lock_check(self, target: RdpWindow | None, cfg: EngineConfig, st: TargetStatus | None) -> None:
        """Check now: look at the remote screen at the next pause, report, unlock if locked and on."""
        with self._lock:
            if self._check_until is None:
                return
            if self._clock() > self._check_until:
                self._check_until = None
                self._detail = "Lock check cancelled: the RDP window was not available within 15 s"
                self._log("warning", self._detail)
                return
            if self.unlocker is None or not self.unlocker.available:
                self._check_until = None
                why = self.unlocker.problem if self.unlocker is not None else "not available in this build"
                self._detail = f"Can't check the remote screen: {why}"
                self._log("warning", self._detail)
                return
        if st is None or not st.ok:
            with self._lock:
                self._detail = f"Lock check waiting: {st.message if st else 'no RDP window selected'}"
            return
        session = self.gate.session_verdict()
        if not session.ok:
            with self._lock:
                self._detail = f"Lock check waiting: {session.message}"
            return
        since = self.gate.seconds_since_user_activity()
        if since is not None and since < self.TEST_REST_S:
            with self._lock:
                self._detail = "Checking the remote screen: keep still for a moment…"
            return
        with self._lock:
            self._check_until = None
            self._check_running = True
            cancel = self._check_cancel
        borrow = None
        try:
            if st.code == BACKGROUND:
                marker = self.gate.activity_marker()
                borrow = self.focus.bring_forward(target)
                if not borrow.ok:
                    with self._lock:
                        self._detail = f"Lock check: {borrow.message}"
                        self._log("warning", self._detail)
                    borrow = None
                    return
                self.gate.absorb_input_since(marker)
            view = self.unlocker.watcher.look(target)
            self._note_lock(view)
            with self._lock:
                self._detail = f"Remote screen: {view.describe()}"
                layout = "; lock-screen layout" if view.locked and view.lock_like else ""
                self._log("info", f"Remote screen: {view.describe()} ({view.reason}{layout})")
            if not view.locked:
                return
            if not cfg.unlock_enabled:
                with self._lock:
                    self._log("info", "Switch on auto-unlock (Unlock tab) to have RDP Nexus unlock it")
                return
            blocker = self._unlock_blocker(target)
            if blocker is not None:
                with self._lock:
                    self._log("warning", f"Not unlocking: {blocker}")
                return
            with self._lock:
                self._detail = "Unlocking the remote PC — keep still…"
            self._after_unlock(self.unlocker.run(target, 1.0, cancel), cfg)
        finally:
            if borrow is not None:
                self.focus.give_back(target, borrow)
            with self._lock:
                self._check_running = False

    def _record(self, r: ActionResult, suspend: bool = True) -> bool:
        with self._lock:
            if r.ok:
                self._log("info", r.message)
                self._detail = r.message
                return True
            self._last_fail_code = r.code
            self._log("warning", r.message)
            self._detail = r.message
        if r.code == "focus_changed" and suspend:
            self._enter_unavailable("Focus changed while a shortcut was being sent")
        return False

    # -- pointer --------------------------------------------------------------------------
    def _pointer_tick(self, target: RdpWindow, cfg: EngineConfig, background: bool = False) -> None:
        if not cfg.pointer_enabled:
            return
        with self._lock:
            state = self._ptr_state
        if state in (PointerState.OFF, PointerState.FAULT, PointerState.SUSPENDED):
            return
        # The real pointer is only ever moved while it rests over the ACTIVE RDP window.  Anywhere
        # else (RDP in the background, or your pointer elsewhere) only the remote pointer is moved.
        posted = cfg.background_input and (background or not self.pointer.cursor_ready(target)[0])
        if posted:
            if state != PointerState.BACKGROUND:
                with self._lock:
                    if self._ptr_state != state or self._run != RunState.RUNNING:
                        return
                    self._set_pointer(PointerState.BACKGROUND, _POINTER_POSTED_DETAIL)
                    self._ptr_due = self._clock() + cfg.pointer_interval_s
                return
            self._posted_glide(target, cfg, background)
            return
        if state == PointerState.BACKGROUND:  # your pointer is back over the active RDP window
            with self._lock:
                if self._manual_hold:
                    self._set_pointer(PointerState.MANUAL, "You took control earlier — pointer movement over the "
                                                           "RDP window stays paused until you resume it")
                else:
                    self._set_pointer(PointerState.ARMING, "Rest the mouse over the RDP window to arm")
            return
        if state == PointerState.ARMING:
            if not self.monitor.running:
                return  # _manage_hook reports failures
            ready, why = self.pointer.cursor_ready(target)
            if not ready:
                with self._lock:
                    self._ptr_detail = why
                return
            since = self.gate.seconds_since_user_activity()
            if since is not None and since < cfg.pointer_rest_s:
                with self._lock:
                    self._ptr_detail = f"Waiting for the mouse to rest ({cfg.pointer_rest_s - since:.0f} s)"
                return
            with self._lock:
                if self._ptr_state != PointerState.ARMING or self._run != RunState.RUNNING:
                    return
                self.monitor.arm()
                self._ptr_expected = self._cursor()
                self._ptr_state = PointerState.ACTIVE
                self._ptr_due = self._clock() + cfg.pointer_interval_s
                self._ptr_detail = "Armed — any manual mouse movement pauses pointer automation"
                self._log("info", "Pointer movement armed")
            return

        if state != PointerState.ACTIVE:
            return
        with self._lock:
            due = self._ptr_due
            cancel = self._cancel
        if due is None or self._clock() < due:
            return
        outcome = self.pointer.glide(target, cfg.pointer_range_px, cfg.idle_guard_s, cancel)
        r = outcome.result
        with self._lock:
            if self._ptr_state != PointerState.ACTIVE or cancel.is_set():
                return
            if outcome.final_pos is not None:
                self._ptr_expected = outcome.final_pos
            if r.code == "manual":
                self._go_manual(r.message.split(": ", 1)[-1])
                return
            if r.code in ("fault", "send_failed"):
                self._set_pointer(PointerState.FAULT, r.message)
                self._log("error", r.message)
                return
            self._ptr_due = self._clock() + cfg.pointer_interval_s
            self._ptr_detail = r.message
            self._log("info" if r.ok else "warning", r.message)

    def _posted_glide(self, target: RdpWindow, cfg: EngineConfig, background: bool) -> None:
        with self._lock:
            due = self._ptr_due
            cancel = self._cancel
        if due is None or self._clock() < due:
            return
        # RDP active but your pointer elsewhere: you may be typing into the session, so the idle guard applies.
        outcome = self.pointer.glide_posted(target, cfg.pointer_range_px, cancel,
                                            idle_guard_s=None if background else cfg.idle_guard_s,
                                            foreground=not background)
        r = outcome.result
        with self._lock:
            if self._ptr_state != PointerState.BACKGROUND or cancel.is_set():
                return
            self._ptr_due = self._clock() + cfg.pointer_interval_s
            self._ptr_detail = r.message if r.ok else f"{r.message} — {_POINTER_POSTED_DETAIL.lower()}"
            self._log("info" if r.ok else "warning", r.message)
