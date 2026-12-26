"""Auto-unlock: get the remote PC past its lock screen with the saved password.

Runs only when auto-unlock is switched on, a password is saved, the lock screen is
recognised (lock_screen.py) and the RDP window is the active window, at a pause in
your typing and mouse use, like every other key RDP Nexus sends.  Every key goes
through KeyboardNavigator.send_steps, so each one is checked first (RDP window still
in front, no keyboard/mouse use, no foreign key held) and everything held is released
the moment that changes.

The flow follows what the remote screen shows, re-reading it after every key:

* clock (lock curtain)        -> Ctrl; if that doesn't lift it, Ctrl+Alt+End (the RDP client
                                 turns it into Ctrl+Alt+Delete on the remote PC); last, Space
                                 (+ Backspace, in case the Space landed in the box)
* "Press Ctrl+Alt+Delete"     -> Ctrl+Alt+End
* empty password / PIN box    -> type the password, Enter, then watch for the desktop
* "password is incorrect"     -> stop
* Welcome / Please wait       -> wait

The password is typed only into a box that RDP Nexus's own key just brought up from the
lock screen, or that shows Windows sign-in wording on a lock-screen layout, or that passed
the Ctrl+Alt+Delete check on a lock-screen layout: Ctrl+Alt+End is sent and the screen
watched for a few seconds.
On a locked PC the box stays where it is (many work PCs show the box straight away, with
no clock screen to go back to).  On an unlocked PC Windows opens its Ctrl+Alt+Delete
options screen instead, which is closed again with Esc and the password is not typed, so
a lookalike (say, a web sign-in page in the remote browser) never receives it.

Never a second guess: after a typed password that is not accepted, auto-unlock stops
(`blocked`) until the password is saved again, so the account can't be locked out by
repeated attempts.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable

import winapi as w
from keyboard_navigation import Key, KeyboardNavigator, KeyEvent, Step
from lock_screen import BOX_VIEWS, LockView, LockWatcher, View
from window_detection import RdpWindow

log = logging.getLogger(__name__)

CTRL = Key("Ctrl", 0x1D)
ALT = Key("Alt", 0x38)
ALTGR = Key("AltGr", 0x38, True)
SHIFT = Key("Shift", 0x2A)
END = Key("End", 0x4F, True)
SPACE = Key("Space", 0x39)
ESC = Key("Esc", 0x01)
ENTER = Key("Enter", 0x1C)
BACKSPACE = Key("Backspace", 0x0E)
_TYPED = "char"  # name of every typed key: never the character itself

PASSWORD_LABEL = "the saved password"


@dataclass(frozen=True)
class Typing:
    mod_ms: int = 20      # between a modifier and the next event
    lead_ms: int = 80     # modifiers of a shortcut held this long before its key
    hold_ms: int = 35     # each key held down
    gap_ms: int = 45      # pause after each typed character
    tail_ms: int = 80     # shortcut key released this long before its modifiers


class UntypeableError(ValueError):
    pass


def chord_steps(keys: tuple[Key, ...], typing: Typing = Typing()) -> list[Step]:
    """Modifiers down, one tap of the last key, modifiers up (reverse order)."""
    *mods, main = keys
    steps = [Step(KeyEvent(m, True), typing.lead_ms if i == len(mods) - 1 else typing.mod_ms)
             for i, m in enumerate(mods)]
    steps.append(Step(KeyEvent(main, True), typing.hold_ms))
    steps.append(Step(KeyEvent(main, False), typing.tail_ms if mods else 0))
    steps += [Step(KeyEvent(m, False), typing.mod_ms) for m in reversed(mods)]
    return steps


def text_steps(text: str, layout: int, caps_on: bool, vk_scan=None, map_vk=None,
               typing: Typing = Typing()) -> list[Step]:
    """Key events that type `text` with the keyboard layout `layout`, as hardware scan codes.

    Scan codes are what the Remote Desktop client forwards, so the remote PC's keyboard layout
    must match this PC's.  Caps Lock (which the client mirrors to the remote PC) is
    compensated for letters.  Raises UntypeableError, never naming the character."""
    vk_scan = vk_scan or (lambda ch, hkl: int(w.VkKeyScanExW(ch, hkl)))
    map_vk = map_vk or (lambda vk, hkl: int(w.MapVirtualKeyExW(vk, w.MAPVK_VK_TO_VSC_EX, hkl)))
    problem = UntypeableError("the password has a character this PC's keyboard layout can't type")
    steps: list[Step] = []
    for ch in text:
        if len(ch.encode("utf-16-le")) != 2:
            raise problem
        res = vk_scan(ch, layout) & 0xFFFF
        if res == 0xFFFF:
            raise problem
        vk, state = res & 0xFF, (res >> 8) & 0xFF
        shift, ctrl, alt = bool(state & 1), bool(state & 2), bool(state & 4)
        if state & ~0x07 or ctrl != alt:  # control characters, Alt-only or IME keys: not plain typing
            raise problem
        if caps_on and 0x41 <= vk <= 0x5A and not ctrl:
            shift = not shift
        sc = map_vk(vk, layout)
        scan, extended = sc & 0xFF, ((sc >> 8) & 0xFF) in (0xE0, 0xE1)
        if not scan:
            raise problem
        key = Key(_TYPED, scan, extended)
        mods = ([CTRL, ALTGR] if ctrl else []) + ([SHIFT] if shift else [])
        steps += [Step(KeyEvent(m, True), typing.mod_ms) for m in mods]
        steps.append(Step(KeyEvent(key, True), typing.hold_ms))
        steps.append(Step(KeyEvent(key, False), typing.mod_ms if mods else typing.gap_ms))
        for i, m in enumerate(reversed(mods)):
            steps.append(Step(KeyEvent(m, False), typing.gap_ms if i == len(mods) - 1 else typing.mod_ms))
    return steps


# --- outcomes ----------------------------------------------------------------------------------
UNLOCKED = "unlocked"          # typed the password and the desktop came back
NOT_LOCKED = "not_locked"      # nothing to do (or it turned out not to be the lock screen)
WRONG_PASSWORD = "wrong_password"
FAILED = "failed"
NO_PASSWORD = "no_password"
BLOCKED = "blocked"
CANNOT_SEE = "cannot_see"
INTERRUPTED = "interrupted"
UNSURE = "unsure"
UNTYPEABLE = "untypeable"


@dataclass(frozen=True)
class UnlockOutcome:
    code: str
    message: str
    typed: bool = False

    @property
    def ok(self) -> bool:
        return self.code in (UNLOCKED, NOT_LOCKED)


class RemoteUnlocker:
    DISMISS = ((CTRL,), (CTRL, ALT, END), (SPACE,))
    DEADLINE_S = 45.0        # the whole flow, before typing
    CONFIRM_S = 20.0         # after Enter: time for the desktop to appear
    SETTLE_S = 0.7           # after a key, before reading the screen again (lock screen animations)
    CHANGE_S = 4.0           # how long to wait for the screen to react to a key
    POLL_S = 0.5
    DIRTY_WORDS = 10         # a lock screen whose box holds text shows about this little (name, picture)

    def __init__(self, keyboard: KeyboardNavigator, watcher: LockWatcher, password: Callable[[], str | None],
                 has_password: Callable[[], bool] | None = None,
                 layout=w.keyboard_layout_of, caps=w.caps_lock_on, vk_scan=None, map_vk=None,
                 clock=time.monotonic, wait=None, typing: Typing = Typing()):
        self.keyboard = keyboard
        self.watcher = watcher
        self._password = password
        self.has_password = has_password or (lambda: bool(password()))
        self._layout = layout
        self._caps = caps
        self._vk_scan = vk_scan
        self._map_vk = map_vk
        self._clock = clock
        self._wait_fn = wait
        self._typing = typing
        self.blocked: str | None = None   # why auto-unlock stopped after a rejected attempt
        self._dirty = False               # typing was cut short: the box may hold part of the password

    # -- state -----------------------------------------------------------------------------
    @property
    def available(self) -> bool:
        return self.watcher.available

    @property
    def problem(self) -> str:
        return self.watcher.problem

    def reset(self) -> None:
        """A new password was saved (or the user asked to try again): allow attempts again."""
        self.blocked = None

    def check_password(self, target: RdpWindow | None = None) -> str | None:
        """Why the saved password can't be used right now (None when it can)."""
        password = self._password()
        if not password:
            return "no password is saved for auto-unlock"
        try:
            self._steps(password, target)
        except UntypeableError as exc:
            return str(exc)
        return None

    def _steps(self, password: str, target: RdpWindow | None) -> list[Step]:
        layout = self._layout(target.hwnd if target is not None else 0)
        return text_steps(password, layout, self._caps(), self._vk_scan, self._map_vk, self._typing)

    # -- helpers ---------------------------------------------------------------------------
    def _wait(self, seconds: float, cancel: threading.Event) -> None:
        if self._wait_fn is not None:
            self._wait_fn(seconds)
        else:
            cancel.wait(seconds)

    def _tap(self, target, guard, cancel, keys: tuple[Key, ...], label: str):
        return self.keyboard.send_steps(target, chord_steps(keys, self._typing), guard, label, cancel)

    def _after_key(self, target, before: LockView, cancel) -> LockView:
        """Re-read the screen until it differs from `before` (or CHANGE_S passes)."""
        self._wait(self.SETTLE_S, cancel)
        end = self._clock() + self.CHANGE_S
        view = self.watcher.look(target)
        while view.view == before.view and self._clock() < end and not cancel.is_set():
            self._wait(self.POLL_S, cancel)
            view = self.watcher.look(target)
        return view

    def _after_check(self, target, before: LockView, cancel) -> LockView:
        """The screen after the Ctrl+Alt+Delete check, once it has settled.

        An unlocked PC gets the whole CHANGE_S to open its options screen (so a slow
        connection can't make a lookalike pass), and a changed screen counts only when two
        readings in a row agree (never one frame of an animation)."""
        self._wait(self.SETTLE_S, cancel)
        end = self._clock() + self.CHANGE_S
        last = self.watcher.look(target)
        while not cancel.is_set() and self._clock() < end:
            self._wait(self.POLL_S, cancel)
            now = self.watcher.look(target)
            if now.view != before.view and now.view == last.view:
                return now
            last = now
        return last

    @staticmethod
    def _stopped(r) -> UnlockOutcome:
        return UnlockOutcome(INTERRUPTED, f"Unlock paused: {r.message}")

    # -- the flow --------------------------------------------------------------------------
    def run(self, target: RdpWindow, idle_guard_s: float, cancel: threading.Event) -> UnlockOutcome:
        """Unlock the remote PC.  The RDP window must already be the active window."""
        if self.blocked:
            return UnlockOutcome(BLOCKED, self.blocked)
        why = self.check_password(target)
        if why:
            return UnlockOutcome(NO_PASSWORD if why.startswith("no password") else UNTYPEABLE, why)
        guard = idle_guard_s
        escaped = False
        view = self.watcher.look(target)
        if self._dirty and view.view != View.UNKNOWN:
            # Typing was cut short: part of the password may still be in the box.  Cleared only on
            # what is still the lock screen (a box with text in it hides its "Password" placeholder,
            # so a lock-screen layout with almost no text counts too), never on a desktop.
            if view.locked or (view.view == View.UNLOCKED and view.lock_like and view.words <= self.DIRTY_WORDS):
                # Esc clears the box on most lock screens; one Backspace per character also
                # clears it where Esc does nothing (lock screens with no clock screen).
                r = self._tap(target, guard, cancel, (ESC,), "Esc")
                if not r.ok:
                    return self._stopped(r)
                escaped = True
                count = len(self._password() or "")
                steps = [s for _ in range(count) for s in chord_steps((BACKSPACE,), self._typing)]
                if steps:
                    r = self.keyboard.send_steps(target, steps, guard, f"Backspace x{count}", cancel)
                    if not r.ok:
                        return self._stopped(r)
                self._wait(self.SETTLE_S, cancel)
                view = self.watcher.look(target)
            self._dirty = False

        deadline = self._clock() + self.DEADLINE_S
        brought_up = False   # our own key turned the lock screen into the password box
        checked = False      # the Ctrl+Alt+Delete check was made
        proven = False       # ...and the box stayed: this is the locked PC's own sign-in screen
        dismissals = cad_presses = sign_in_waits = 0
        cleared_incorrect = False
        while True:
            if cancel.is_set():
                return UnlockOutcome(INTERRUPTED, "Unlock stopped: automation was paused or stopped")
            if self._clock() > deadline:
                return UnlockOutcome(FAILED, "The remote lock screen did not respond as expected within "
                                             f"{self.DEADLINE_S:.0f} s; the password was not typed")
            v = view.view
            if v == View.UNKNOWN:
                return UnlockOutcome(CANNOT_SEE, "Can't see the remote screen")
            if v == View.UNLOCKED:
                return UnlockOutcome(NOT_LOCKED, "The remote PC is not locked")
            if v == View.BUSY:
                self._wait(self.POLL_S, cancel)
                view = self.watcher.look(target)
                continue
            if v == View.SECURITY:
                r = self._tap(target, guard, cancel, (ESC,), "Esc")
                if not r.ok:
                    return self._stopped(r)
                if cad_presses:
                    return UnlockOutcome(NOT_LOCKED, "That was not the lock screen: Ctrl+Alt+Delete opened the "
                                                     "options screen, which was closed again")
                view = self._after_key(target, view, cancel)
                continue
            if v == View.INCORRECT:
                if cleared_incorrect:
                    return UnlockOutcome(FAILED, "The remote PC keeps showing \"password is incorrect\"")
                # Left from an earlier attempt (ours end the flow before this): Enter presses its OK.
                r = self._tap(target, guard, cancel, (ENTER,), "Enter")
                if not r.ok:
                    return self._stopped(r)
                cleared_incorrect = True
                view = self._after_key(target, view, cancel)
                continue
            if v == View.CTRL_ALT_DEL:
                if cad_presses >= 2:
                    return UnlockOutcome(FAILED, "Ctrl+Alt+Delete did not bring up the sign-in screen")
                r = self._tap(target, guard, cancel, (CTRL, ALT, END), "Ctrl+Alt+End")
                if not r.ok:
                    return self._stopped(r)
                cad_presses += 1
                brought_up = True
                view = self._after_key(target, view, cancel)
                continue
            if v == View.CURTAIN:
                if dismissals >= len(self.DISMISS):
                    return UnlockOutcome(FAILED, "The remote lock screen did not go away")
                keys = self.DISMISS[dismissals]
                dismissals += 1
                steps = chord_steps(keys, self._typing)
                if keys == (SPACE,):  # last resort; if the Space landed in the password box, take it out
                    steps += chord_steps((BACKSPACE,), self._typing)
                r = self.keyboard.send_steps(target, steps, guard, "+".join(k.name for k in keys), cancel)
                if not r.ok:
                    return self._stopped(r)
                if END in keys:
                    cad_presses += 1
                brought_up = True
                view = self._after_key(target, view, cancel)
                continue
            if v in BOX_VIEWS:
                # After the check, the lock-screen layout is still required (nothing along the top
                # edge, no taskbar clock), in case the Remote Desktop client ignored the shortcut.
                if brought_up or (view.lock_like and (proven or view.phrase)):
                    return self._type_password(target, guard, cancel)
                if not checked:
                    # Prove it: on a locked PC Ctrl+Alt+Delete leaves the box where it is; on an
                    # unlocked one it opens the options screen (closed again by the SECURITY branch).
                    r = self._tap(target, guard, cancel, (CTRL, ALT, END), "Ctrl+Alt+End")
                    if not r.ok:
                        return self._stopped(r)
                    checked = True
                    cad_presses += 1
                    view = self._after_check(target, view, cancel)
                    proven = view.view in BOX_VIEWS
                    if proven:
                        log.info("The password box stayed after Ctrl+Alt+Delete: it is the remote PC's lock screen")
                    continue
                return UnlockOutcome(UNSURE, "This looks like a password box, but not certainly the Windows lock "
                                             "screen, so the password was not typed")
            if v == View.SIGN_IN:
                if not escaped:
                    r = self._tap(target, guard, cancel, (ESC,), "Esc")
                    if not r.ok:
                        return self._stopped(r)
                    escaped = True
                    view = self._after_key(target, view, cancel)
                    continue
                if sign_in_waits >= 3:
                    return UnlockOutcome(UNSURE, "The sign-in screen shows no empty password box, so the "
                                                 "password was not typed")
                sign_in_waits += 1
                self._wait(1.0, cancel)
                view = self.watcher.look(target)
                continue
            return UnlockOutcome(FAILED, f"Unexpected remote screen: {view.describe()}")

    def _type_password(self, target, guard, cancel) -> UnlockOutcome:
        password = self._password()
        if not password:
            return UnlockOutcome(NO_PASSWORD, "no password is saved for auto-unlock")
        try:
            steps = self._steps(password, target)
        except UntypeableError as exc:
            return UnlockOutcome(UNTYPEABLE, str(exc))
        finally:
            password = None  # noqa: F841 - drop the plain text as soon as it has become key events
        self._dirty = True
        r = self.keyboard.send_steps(target, steps, guard, PASSWORD_LABEL, cancel)
        if not r.ok:
            return UnlockOutcome(INTERRUPTED, f"Typing the password stopped: {r.message.split(': ', 1)[-1]}")
        r = self._tap(target, guard, cancel, (ENTER,), "Enter")
        if not r.ok:
            return UnlockOutcome(INTERRUPTED, f"The password was typed but Enter was not sent: "
                                              f"{r.message.split(': ', 1)[-1]}")
        self._dirty = False
        log.info("Typed the saved password into the remote lock screen and pressed Enter")
        return self._confirm(target, cancel)

    def _confirm(self, target, cancel) -> UnlockOutcome:
        end = self._clock() + self.CONFIRM_S
        box_since = None
        self._wait(1.0, cancel)
        while self._clock() < end and not cancel.is_set():
            view = self.watcher.look(target)
            v = view.view
            if v == View.UNLOCKED:
                self.watcher.forget()
                return UnlockOutcome(UNLOCKED, "Unlocked the remote PC", typed=True)
            if v == View.INCORRECT:
                self.blocked = "the remote PC said the saved password is incorrect"
                return UnlockOutcome(WRONG_PASSWORD, "The remote PC said the password is incorrect; auto-unlock "
                                                     "stopped so your account isn't locked out", typed=True)
            if v in BOX_VIEWS or v == View.CURTAIN:
                # Back to an empty box (or the clock) without the desktop: the password was not taken.
                box_since = box_since if box_since is not None else self._clock()
                if self._clock() - box_since >= 2.0:
                    self.blocked = "the remote PC did not accept the saved password"
                    return UnlockOutcome(FAILED, "The remote PC still shows its lock screen after the password; "
                                                 "auto-unlock stopped so your account isn't locked out", typed=True)
            else:
                box_since = None
            self._wait(self.POLL_S, cancel)
        if cancel.is_set():
            return UnlockOutcome(INTERRUPTED, "Stopped while waiting for the remote desktop", typed=True)
        self.blocked = "the remote PC did not unlock after the saved password was typed"
        return UnlockOutcome(FAILED, f"The remote PC did not unlock within {self.CONFIRM_S:.0f} s of typing the "
                                     "password; auto-unlock stopped so your account isn't locked out", typed=True)
