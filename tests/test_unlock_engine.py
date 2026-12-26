"""The engine's side of auto-unlock: when it looks for the remote lock screen, when it unlocks,
and that it waits for your pause, backs off after failures and stops after a rejected password.
The unlocker and watcher are fakes; no input is sent and nothing is read from the screen."""

import pytest

import unlock as ul
from lock_screen import LockView, View
from scheduler import AutomationEngine, EngineConfig
from test_scheduler import (
    TARGET, Clock, FakeFocus, FakeGate, FakeInspector, FakeKeyboard, FakeMonitor, FakePointer, FakeRdpKeys,
    FakeScreen, run_for,
)
from window_detection import NOT_FOREGROUND

LOCKED = LockView(View.CURTAIN, "big clock and date", 3, True, False)
UNLOCKED = LockView(View.UNLOCKED, "no lock screen", 200)


class FakeWatcher:
    def __init__(self):
        self.silent = UNLOCKED     # what look_silently returns (None: can't see)
        self.front = UNLOCKED      # what look returns (RDP window in front)
        self.silent_looks = 0
        self.front_looks = 0

    def look_silently(self, target):
        self.silent_looks += 1
        return self.silent

    def look(self, target):
        self.front_looks += 1
        return self.front

    def capture_front(self, target):  # a picture taken while the RDP window is in front...
        self.captures = getattr(self, "captures", 0) + 1
        return ("picture", self.front)

    def judge(self, shot):            # ...read afterwards: what the screen showed when it was taken
        self.front_looks += 1
        return shot[1]

    def forget(self):
        pass


class FakeUnlocker:
    def __init__(self, watcher):
        self.watcher = watcher
        self.available = True
        self.problem = ""
        self.blocked = None
        self.saved = True
        self.runs = []
        self.outcomes = []
        self.resets = 0

    def has_password(self):
        return self.saved

    def check_password(self, target=None):
        return None if self.saved else "no password is saved for auto-unlock"

    def reset(self):
        self.resets += 1
        self.blocked = None

    def run(self, target, guard, cancel):
        self.runs.append(guard)
        out = self.outcomes.pop(0) if self.outcomes else ul.UnlockOutcome(ul.UNLOCKED, "Unlocked the remote PC", True)
        if out.code == ul.UNLOCKED:
            self.watcher.silent = self.watcher.front = UNLOCKED
        if out.code == ul.WRONG_PASSWORD:
            self.blocked = "the remote PC said the saved password is incorrect"
        return out


CFG = EngineConfig(interval_s=13 * 60, switch_shortcut="alt_pageup", scroll_key="page", pointer_enabled=False,
                   action_gap_s=0, background_input=False, unlock_enabled=True)


@pytest.fixture
def env():
    clock = Clock()
    insp = FakeInspector()
    gate = FakeGate(clock)
    kb = FakeKeyboard()
    mon = FakeMonitor()
    ptr = FakePointer(mon)
    focus = FakeFocus()
    watcher = FakeWatcher()
    unlocker = FakeUnlocker(watcher)
    eng = AutomationEngine(insp, gate, kb, ptr, mon, CFG, clock=clock, cursor=ptr._cursor, start_thread=False,
                           rdp_keys=FakeRdpKeys(), screen_watcher=FakeScreen(), focus=focus, unlocker=unlocker)
    eng.set_target(TARGET)
    return eng, clock, insp, gate, kb, focus, watcher, unlocker


def messages(eng):
    return [e.message for e in eng.snapshot().events]


def test_switched_off_never_looks(env):
    eng, clock, insp, gate, kb, focus, watcher, unlocker = env
    eng.set_config(EngineConfig(**{**CFG.__dict__, "unlock_enabled": False}))
    eng.start()
    run_for(eng, clock, 800)
    assert watcher.silent_looks == watcher.front_looks == 0 and unlocker.runs == []
    assert len(kb.sent) == 2  # app switching unchanged
    assert eng.snapshot().unlock_status == "Off"


def test_looks_every_30_s_and_unlocks_a_lock_at_your_next_pause(env):
    eng, clock, insp, gate, kb, focus, watcher, unlocker = env
    eng.start()
    run_for(eng, clock, 95)
    assert 3 <= watcher.silent_looks <= 4 and unlocker.runs == []
    assert eng.snapshot().remote_locked is False and eng.snapshot().unlock_status.startswith("Not locked")
    watcher.silent = LOCKED
    for _ in range(31):                # you keep typing
        gate.mark_user_activity()
        run_for(eng, clock, 1)
    assert unlocker.runs == []         # waits for your pause
    assert "Unlock due" in eng.snapshot().detail and eng.snapshot().remote_locked
    run_for(eng, clock, 5)
    assert unlocker.runs == [3.0] and focus.calls == []  # RDP in front: no focus borrowed
    snap = eng.snapshot()
    assert snap.remote_locked is False and "last unlocked at" in snap.unlock_status
    assert snap.countdown_s == pytest.approx(13 * 60, abs=5)  # typing the password restarted the countdown
    assert any("unlocking it at your next pause" in m for m in messages(eng))


def test_background_lock_found_at_the_app_switch_is_unlocked_at_the_next_pause(env):
    eng, clock, insp, gate, kb, focus, watcher, unlocker = env
    eng.set_config(EngineConfig(**{**CFG.__dict__, "background_input": True}))
    insp.code = NOT_FOREGROUND
    watcher.silent = None              # minimized: can't be seen without bringing it forward
    watcher.front = LOCKED
    eng.start()
    run_for(eng, clock, 13 * 60 + 2)
    # The app switch keeps its short moment in front (the picture is read after focus is back);
    # the lock it saw is unlocked in a second short moment, at the next pause.
    assert focus.calls == ["forward", "back", "forward", "back"] and unlocker.runs == [3.0]
    assert len(kb.sent) == 2           # the switch went to the lock screen, which ignores it
    assert eng.snapshot().remote_locked is False
    assert any("unlocking it at your next pause" in m for m in messages(eng))
    run_for(eng, clock, 13 * 60 + 2)
    assert len(kb.sent) == 4           # next cycle: switches as usual


def test_foreground_lock_found_at_the_app_switch_is_unlocked_instead_of_switching(env):
    eng, clock, insp, gate, kb, focus, watcher, unlocker = env
    watcher.silent = None              # e.g. the regular check hasn't seen it yet
    watcher.front = LOCKED
    eng.start()
    run_for(eng, clock, 13 * 60 + 2)
    assert unlocker.runs == [3.0] and focus.calls == []
    assert kb.sent == []               # RDP in front: no Alt+Tab / Page Down into the lock screen


def test_app_switch_on_an_unlocked_screen_reads_the_picture_after_focus_is_back(env):
    eng, clock, insp, gate, kb, focus, watcher, unlocker = env
    eng.set_config(EngineConfig(**{**CFG.__dict__, "background_input": True}))
    insp.code = NOT_FOREGROUND
    watcher.silent = None
    eng.start()
    run_for(eng, clock, 13 * 60 + 2)
    assert focus.calls == ["forward", "back"] and len(kb.sent) == 2 and unlocker.runs == []
    assert watcher.captures == 1 and watcher.front_looks == 1
    assert eng.snapshot().remote_locked is False


def test_failures_back_off_and_a_rejected_password_stops_everything(env):
    eng, clock, insp, gate, kb, focus, watcher, unlocker = env
    watcher.silent = watcher.front = LOCKED
    unlocker.outcomes = [ul.UnlockOutcome(ul.UNSURE, "not certainly the lock screen"),
                         ul.UnlockOutcome(ul.CANNOT_SEE, "Can't see the remote screen")]
    eng.start()
    run_for(eng, clock, 2)             # first attempt at t=1
    assert len(unlocker.runs) == 1
    run_for(eng, clock, 55)
    assert len(unlocker.runs) == 1     # backs off 60 s
    run_for(eng, clock, 10)            # second attempt at t=61
    assert len(unlocker.runs) == 2
    unlocker.outcomes = [ul.UnlockOutcome(ul.WRONG_PASSWORD, "The remote PC said the password is incorrect", True)]
    run_for(eng, clock, 100)
    assert len(unlocker.runs) == 2     # then 120 s
    run_for(eng, clock, 20)
    assert len(unlocker.runs) == 3 and unlocker.blocked
    run_for(eng, clock, 3600)
    assert len(unlocker.runs) == 3     # never a second guess
    assert eng.snapshot().unlock_status.startswith("Stopped:")
    assert sum("but auto-unlock stopped" in m for m in messages(eng)) == 1  # said once, not every check
    eng.unlock_password_changed()      # you saved the password again
    assert unlocker.resets == 1
    run_for(eng, clock, 35)
    assert len(unlocker.runs) == 4


def test_interrupted_unlock_is_retried_at_the_next_pause(env):
    eng, clock, insp, gate, kb, focus, watcher, unlocker = env
    watcher.silent = watcher.front = LOCKED
    unlocker.outcomes = [ul.UnlockOutcome(ul.INTERRUPTED, "Typing the password stopped: you used the keyboard")]
    eng.start()
    run_for(eng, clock, 2)
    assert len(unlocker.runs) == 1
    run_for(eng, clock, 3)
    assert len(unlocker.runs) == 2 and eng.snapshot().remote_locked is False


def test_time_spent_unlocking_is_not_taken_for_a_sleep(env):
    eng, clock, insp, gate, kb, focus, watcher, unlocker = env
    watcher.silent = watcher.front = LOCKED
    real_run = unlocker.run

    def slow_run(target, guard, cancel):  # watching the screen after each key takes a while
        clock.advance(9)
        return real_run(target, guard, cancel)

    unlocker.run = slow_run
    eng.start()
    run_for(eng, clock, 5)
    assert len(unlocker.runs) == 1
    assert not any("pause in timing" in m for m in messages(eng))


def test_no_saved_password_means_no_attempt(env):
    eng, clock, insp, gate, kb, focus, watcher, unlocker = env
    unlocker.saved = False
    watcher.silent = watcher.front = LOCKED
    eng.start()
    run_for(eng, clock, 13 * 60 + 2)
    assert unlocker.runs == [] and kb.sent == []
    assert "Save the remote PC's password" in eng.snapshot().unlock_status


def test_check_now_reports_and_unlocks_even_when_stopped(env):
    eng, clock, insp, gate, kb, focus, watcher, unlocker = env
    watcher.front = UNLOCKED
    assert eng.check_lock_now() and eng.checking
    run_for(eng, clock, 2)
    assert not eng.checking and unlocker.runs == []
    assert any("Remote screen: not locked" in m for m in messages(eng))
    watcher.front = LOCKED
    eng.check_lock_now()
    run_for(eng, clock, 2)
    assert unlocker.runs == [1.0]
    assert any("Remote screen: lock screen (clock)" in m for m in messages(eng))


def test_check_now_brings_a_background_window_forward_and_back(env):
    eng, clock, insp, gate, kb, focus, watcher, unlocker = env
    eng.set_config(EngineConfig(**{**CFG.__dict__, "background_input": True, "unlock_enabled": False}))
    insp.code = NOT_FOREGROUND
    watcher.front = LOCKED
    eng.check_lock_now()
    run_for(eng, clock, 2)
    assert focus.calls == ["forward", "back"] and unlocker.runs == []  # auto-unlock off: only reports
    assert any("Switch on auto-unlock" in m for m in messages(eng))


def test_settings_round_trip():
    from settings import validate
    assert validate({}).unlock_enabled is False
    assert validate({"unlock_enabled": True}).unlock_enabled is True
    assert validate({"unlock_enabled": "yes"}).unlock_enabled is False
    assert EngineConfig.from_settings(validate({"unlock_enabled": True})).unlock_enabled
