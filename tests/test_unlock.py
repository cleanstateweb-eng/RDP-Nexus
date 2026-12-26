"""Auto-unlock: typing the password as scan codes, and the unlock flow against a fake remote
lock screen that reacts to the keys it receives.  No real input is sent and nothing is read
from the screen."""

import threading

import pytest

import unlock as ul
from keyboard_navigation import ActionResult, Key
from lock_screen import LockView, View
from unlock import PASSWORD_LABEL, RemoteUnlocker, UntypeableError, chord_steps, text_steps
from window_detection import RdpWindow

TARGET = RdpWindow(42, 7, "mstsc.exe", "TscShellContainerClass", "host - Remote Desktop Connection", True)

# --- a tiny US keyboard layout (VkKeyScanEx / MapVirtualKeyEx stand-ins) --------------------------
_ROWS = {"qwertyuiop": 0x10, "asdfghjkl": 0x1E, "zxcvbnm": 0x2C}
SCAN = {ord(c.upper()): base + i for row, base in _ROWS.items() for i, c in enumerate(row)}
SCAN.update({ord(str(d)): 0x02 + (d - 1) for d in range(1, 10)})
SCAN.update({ord("0"): 0x0B, 0x20: 0x39, 0xBD: 0x0C, 0xBB: 0x0D, 0xBC: 0x33, 0xBE: 0x34, 0xBF: 0x35})
SHIFTED_DIGITS = dict(zip("!@#$%^&*()", "1234567890"))
PUNCT = {"-": (0xBD, 0), "_": (0xBD, 1), "=": (0xBB, 0), "+": (0xBB, 1), ",": (0xBC, 0), ".": (0xBE, 0),
         "/": (0xBF, 0), "?": (0xBF, 1), " ": (0x20, 0)}


def vk_scan(ch, _layout):
    if ch.isascii() and ch.isalpha():
        return ord(ch.upper()) | (0x100 if ch.isupper() else 0)
    if ch.isdigit() and ch.isascii():
        return ord(ch)
    if ch in SHIFTED_DIGITS:
        return ord(SHIFTED_DIGITS[ch]) | 0x100
    if ch in PUNCT:
        vk, shift = PUNCT[ch]
        return vk | (0x100 if shift else 0)
    if ch == "€":  # € = AltGr+E on many European layouts
        return ord("E") | 0x600
    return -1


def map_vk(vk, _layout):
    return SCAN.get(vk, 0)


REVERSE = {}
for code, scan in SCAN.items():
    REVERSE[scan] = code


def decode(steps, caps=False):
    """What the remote PC would type for these key events (US layout)."""
    out, shift, altgr = [], False, False
    for st in steps:
        k, down = st.event.key, st.event.down
        if k == ul.SPACE:
            if down:
                out.append(" ")
            continue
        if k == ul.SHIFT:
            shift = down
            continue
        if k == ul.ALTGR:
            altgr = down
            continue
        if k == ul.CTRL or not down:
            continue
        if k == ul.BACKSPACE:
            if out:
                out.pop()
            continue
        assert k.name == "char"  # the character itself never appears in a key's name
        vk = REVERSE[k.scan]
        if altgr:
            out.append("€")
        elif 0x41 <= vk <= 0x5A:
            out.append(chr(vk) if shift != caps else chr(vk).lower())
        elif 0x30 <= vk <= 0x39:
            out.append({v: s for s, v in SHIFTED_DIGITS.items()}[chr(vk)] if shift else chr(vk))
        else:
            out.append(next(c for c, (v, s) in PUNCT.items() if v == vk and bool(s) == shift))
    return "".join(out)


@pytest.mark.parametrize("text", ["Pa55word!", "hello world", "A-b_C=d+e,f.g/h?", "1234"])
def test_text_steps_round_trip(text):
    steps = text_steps(text, 0, False, vk_scan, map_vk)
    assert decode(steps) == text
    assert all(isinstance(s.event.key, Key) for s in steps)


def test_caps_lock_is_compensated_for_letters_only():
    steps = text_steps("Ab1!", 0, True, vk_scan, map_vk)
    assert decode(steps, caps=True) == "Ab1!"


def test_altgr_characters_use_ctrl_and_right_alt():
    steps = text_steps("€", 0, False, vk_scan, map_vk)
    downs = [s.event.key for s in steps if s.event.down]
    assert downs[:2] == [ul.CTRL, ul.ALTGR] and decode(steps) == "€"
    assert all(not s.event.down for s in steps[-3:])  # everything released at the end


def test_untypeable_character_is_refused_without_naming_it():
    with pytest.raises(UntypeableError) as err:
        text_steps("café", 0, False, vk_scan, map_vk)
    assert "é" not in str(err.value)


def test_chord_steps_order():
    steps = chord_steps((ul.CTRL, ul.ALT, ul.END))
    seq = [(s.event.key.name, s.event.down) for s in steps]
    assert seq == [("Ctrl", True), ("Alt", True), ("End", True), ("End", False), ("Alt", False), ("Ctrl", False)]
    assert ul.END.extended


# --- a remote lock screen that reacts to keys ------------------------------------------------------

class FakeRemote:
    def __init__(self, start="curtain", password="Pa55word!", dismiss=("Ctrl",), phrase=False,
                 esc_to_curtain=True, accept=True, lookalike=False, typed_space=False, cad_lifts=True,
                 lock_layout=None, cad_works=True, slow=0, flicker=0):
        self.state = start
        self.cad_lifts = cad_lifts      # Ctrl+Alt+End lifts the clock
        self.password = password
        self.dismiss = dismiss
        self.phrase = phrase
        self.esc_to_curtain = esc_to_curtain  # False: no clock screen to go back to (many work PCs)
        self.accept = accept
        self.lookalike = lookalike      # actually a normal desktop that only looks like this screen
        self.typed_space = typed_space  # the dismissal Space also lands in the box
        # the box screen has the lock-screen layout (a lookalike normally doesn't: browser bars, taskbar)
        self.lock_layout = (not lookalike) if lock_layout is None else lock_layout
        self.cad_works = cad_works      # False: the Remote Desktop client ignores Ctrl+Alt+End
        self.slow = slow                # the options screen appears only after this many looks
        self.flicker = flicker          # blank frames right after Ctrl+Alt+End
        self._pending = None            # (looks left, state) of a screen that is on its way
        self._blank = 0
        self._back = None               # where Esc on the options screen returns to
        self.box = ""
        self.labels = []

    def view(self):
        if self._pending is not None:
            left, state = self._pending
            self._pending = None if left <= 1 else (left - 1, state)
            if left <= 1:
                self.state = state
        if self._blank:
            self._blank -= 1
            return LockView(View.UNLOCKED, "no text on the remote screen", 0)
        s = self.state
        if s == "curtain":
            return LockView(View.CURTAIN, "clock", 3, True, False)
        if s == "cad":
            return LockView(View.CTRL_ALT_DEL, "cad", 6, True, False)
        if s == "box":
            if self.box:  # text in the box hides its "Password" placeholder
                return LockView(View.SIGN_IN, "filled", 4, True, True) if self.phrase else \
                    LockView(View.UNLOCKED, "no lock screen", 2, self.lock_layout)
            return LockView(View.PASSWORD, "box", 4, self.lock_layout, self.phrase)
        if s == "incorrect":
            return LockView(View.INCORRECT, "incorrect", 6, True, False)
        if s == "security":
            return LockView(View.SECURITY, "options", 8)
        if s == "blind":
            return LockView(View.UNKNOWN, "can't see")
        return LockView(View.UNLOCKED, "desktop", 120)

    def receive(self, steps, label):
        self.labels.append(label)
        if label == PASSWORD_LABEL:
            if self.state == "box":
                self.box = decode(steps)
            return
        s = self.state
        if label == "Ctrl+Alt+End":
            if not self.cad_works:
                return
            self._blank = self.flicker
        if s == "curtain" and label in self.dismiss:
            if self.lookalike:
                return
            self.state = "box"
            self.box = decode(steps) if (label == "Space" and self.typed_space) else ""
        elif s == "curtain" and label == "Ctrl+Alt+End" and (self.cad_lifts or self.lookalike):
            if self.lookalike:
                self._back, self.state = "curtain", "security"
            else:
                self.state = "box"
        elif s == "cad" and label == "Ctrl+Alt+End":
            self.state = "box"
        elif s == "box" and label == "Ctrl+Alt+End":
            if self.lookalike:  # an unlocked PC: Windows opens its options screen (maybe slowly)
                self._back = "box"
                if self.slow:
                    self._pending = (self.slow, "security")
                else:
                    self.state = "security"
            # a locked PC's sign-in screen stays as it is
        elif s == "box" and label == "Esc" and self.esc_to_curtain and not self.lookalike:
            self.state, self.box = "curtain", ""
        elif s == "box" and label.startswith("Backspace"):
            n = sum(1 for st in steps if st.event.down)
            self.box = self.box[:max(0, len(self.box) - n)]
        elif s == "box" and label == "Enter":
            self.state = "desktop" if (self.accept and self.box == self.password) else "incorrect"
            self.box = ""
        elif s == "incorrect" and label == "Enter":
            self.state = "box"
        elif s == "desktop" and label == "Ctrl+Alt+End":
            self._back, self.state = "desktop", "security"
        elif s == "security" and label == "Esc":
            self.state = self._back or "desktop"


class FakeKeyboard:
    def __init__(self, remote, fail_on=None, partial=None):
        self.remote = remote
        self.fail_on = fail_on
        self.partial = partial  # with fail_on: this many characters arrive before the interruption

    def send_steps(self, target, steps, guard, text, cancel=None):
        if self.fail_on == text:
            self.fail_on = None
            if self.partial and text == PASSWORD_LABEL and self.remote.state == "box":
                self.remote.labels.append(text)
                self.remote.box = decode(steps)[:self.partial]
            return ActionResult(False, "user_active", f"{text} interrupted: you used the keyboard or mouse; "
                                                      "keys released")
        self.remote.receive(steps, text)
        return ActionResult(True, "ok", f"Sent {text}")


class FakeWatcher:
    def __init__(self, remote):
        self.remote = remote
        self.available = True
        self.problem = ""

    def look(self, target):
        return self.remote.view()

    def forget(self):
        pass


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def wait(self, s):
        self.t += s


def make(remote, password="Pa55word!", fail_on=None, partial=None):
    clock = Clock()
    kb = FakeKeyboard(remote, fail_on, partial)
    u = RemoteUnlocker(kb, FakeWatcher(remote), lambda: password, layout=lambda hwnd: 0, caps=lambda: False,
                       vk_scan=vk_scan, map_vk=map_vk, clock=clock, wait=clock.wait)
    return u, kb, clock


def run(u):
    return u.run(TARGET, 3.0, threading.Event())


def test_curtain_then_password_then_desktop():
    remote = FakeRemote()
    u, *_ = make(remote)
    out = run(u)
    assert out.code == ul.UNLOCKED and out.typed and out.ok
    assert remote.labels == ["Ctrl", PASSWORD_LABEL, "Enter"] and remote.state == "desktop"


def test_lock_that_needs_ctrl_alt_delete_to_lift_the_clock():
    remote = FakeRemote(dismiss=())  # Ctrl does nothing; Ctrl+Alt+End reveals the box
    u, *_ = make(remote)
    assert run(u).code == ul.UNLOCKED
    assert remote.labels == ["Ctrl", "Ctrl+Alt+End", PASSWORD_LABEL, "Enter"]


def test_press_ctrl_alt_delete_prompt():
    remote = FakeRemote(start="cad")
    u, *_ = make(remote)
    assert run(u).code == ul.UNLOCKED
    assert remote.labels == ["Ctrl+Alt+End", PASSWORD_LABEL, "Enter"]


def test_space_dismissal_is_wiped_before_typing():
    remote = FakeRemote(dismiss=("Space",), typed_space=True, cad_lifts=False)
    u, *_ = make(remote)
    assert run(u).code == ul.UNLOCKED  # the stray space was removed: the box held exactly the password
    assert remote.labels == ["Ctrl", "Ctrl+Alt+End", "Space", PASSWORD_LABEL, "Enter"]


def test_box_already_showing_with_windows_wording_is_typed_into():
    remote = FakeRemote(start="box", phrase=True)
    u, *_ = make(remote)
    assert run(u).code == ul.UNLOCKED
    assert remote.labels == [PASSWORD_LABEL, "Enter"]


@pytest.mark.parametrize("esc_to_curtain", [False, True])
def test_box_already_showing_without_wording_is_checked_with_ctrl_alt_delete(esc_to_curtain):
    # A work PC's lock screen: picture, name and the box straight away, no clock screen and no
    # "Sign-in options".  The box stays after Ctrl+Alt+Delete, so it is the lock screen.
    remote = FakeRemote(start="box", phrase=False, esc_to_curtain=esc_to_curtain)
    u, *_ = make(remote)
    out = run(u)
    assert out.code == ul.UNLOCKED and out.typed
    assert remote.labels == ["Ctrl+Alt+End", PASSWORD_LABEL, "Enter"] and remote.state == "desktop"


def test_lookalike_password_box_never_receives_the_password():
    remote = FakeRemote(start="box", lookalike=True)  # e.g. a web sign-in page in the remote browser
    u, *_ = make(remote)
    out = run(u)
    assert out.code == ul.NOT_LOCKED and not out.typed and "not the lock screen" in out.message
    assert remote.labels == ["Ctrl+Alt+End", "Esc"] and remote.state == "box"  # options screen closed again


def test_lookalike_with_a_lock_screen_layout_is_caught_by_ctrl_alt_delete():
    remote = FakeRemote(start="box", lookalike=True, lock_layout=True)  # e.g. a full-screen sign-in page
    u, *_ = make(remote)
    out = run(u)
    assert out.code == ul.NOT_LOCKED and PASSWORD_LABEL not in remote.labels
    assert remote.labels == ["Ctrl+Alt+End", "Esc"]


def test_slow_options_screen_is_still_caught():
    remote = FakeRemote(start="box", lookalike=True, lock_layout=True, slow=5)  # appears ~2.7 s after the key
    u, *_ = make(remote)
    out = run(u)
    assert out.code == ul.NOT_LOCKED and PASSWORD_LABEL not in remote.labels
    assert remote.labels == ["Ctrl+Alt+End", "Esc"] and remote.state == "box"


def test_ignored_shortcut_without_a_lock_screen_layout_never_types():
    # The client swallowed Ctrl+Alt+End, so nothing happened; the page has browser bars: not trusted.
    remote = FakeRemote(start="box", lookalike=True, cad_works=False)
    u, *_ = make(remote)
    out = run(u)
    assert out.code == ul.UNSURE and not out.typed
    assert PASSWORD_LABEL not in remote.labels and "Enter" not in remote.labels


@pytest.mark.parametrize("lookalike", [False, True])
def test_one_blank_frame_after_the_check_is_not_trusted(lookalike):
    remote = FakeRemote(start="box", lookalike=lookalike, lock_layout=True, flicker=1)
    u, *_ = make(remote)
    out = run(u)
    if lookalike:  # blank, then the options screen: closed again, nothing typed
        assert out.code == ul.NOT_LOCKED and remote.labels == ["Ctrl+Alt+End", "Esc"]
    else:          # blank, then the same box: still the lock screen
        assert out.code == ul.UNLOCKED and remote.labels == ["Ctrl+Alt+End", PASSWORD_LABEL, "Enter"]


def test_password_cut_short_is_wiped_where_esc_does_nothing():
    remote = FakeRemote(start="box", esc_to_curtain=False)
    u, *_ = make(remote, fail_on=PASSWORD_LABEL, partial=3)
    assert run(u).code == ul.INTERRUPTED and remote.box == "Pa5"
    remote.labels.clear()
    out = run(u)  # the box holds text, so its placeholder is hidden: still cleared, then typed
    assert out.code == ul.UNLOCKED and remote.state == "desktop"
    assert remote.labels == ["Esc", "Backspace x9", "Ctrl+Alt+End", PASSWORD_LABEL, "Enter"]


def test_password_cut_short_is_never_wiped_on_a_desktop():
    remote = FakeRemote(start="box", esc_to_curtain=False)
    u, *_ = make(remote, fail_on=PASSWORD_LABEL, partial=3)
    run(u)
    remote.state, remote.box = "desktop", ""  # you unlocked it yourself in the meantime
    remote.labels.clear()
    assert run(u).code == ul.NOT_LOCKED and remote.labels == []  # no Esc or Backspace into your work
    assert not u._dirty


def test_desktop_mistaken_for_the_clock_is_left_alone():
    remote = FakeRemote(lookalike=True)  # looks like the curtain, but keys don't lift it
    u, *_ = make(remote)
    out = run(u)
    assert out.code == ul.NOT_LOCKED and "not the lock screen" in out.message
    assert remote.labels == ["Ctrl", "Ctrl+Alt+End", "Esc"] and remote.state == "curtain"
    assert PASSWORD_LABEL not in remote.labels


def test_wrong_password_stops_auto_unlock_until_the_password_is_saved_again():
    remote = FakeRemote(password="something else")
    u, *_ = make(remote, password="Pa55word!")
    out = run(u)
    assert out.code == ul.WRONG_PASSWORD and out.typed and u.blocked
    remote.labels.clear()
    again = run(u)
    assert again.code == ul.BLOCKED and remote.labels == []  # no second guess
    u.reset()
    assert run(u).code != ul.BLOCKED


def test_back_to_an_empty_box_after_enter_also_stops():
    remote = FakeRemote(accept=False)
    remote_view = remote.view

    def view():  # Enter is swallowed: an empty box again, no "incorrect" message
        return LockView(View.PASSWORD, "box", 4, True, False) if remote.state == "incorrect" else remote_view()

    remote.view = view
    u, *_ = make(remote)
    out = run(u)
    assert out.code == ul.FAILED and out.typed and u.blocked


def test_no_password_or_untypeable_password_sends_nothing():
    remote = FakeRemote()
    u, *_ = make(remote, password=None)
    assert run(u).code == ul.NO_PASSWORD and remote.labels == []
    u, *_ = make(remote, password="café")
    out = run(u)
    assert out.code == ul.UNTYPEABLE and remote.labels == [] and "é" not in out.message


def test_typing_interrupted_by_you_is_retried_cleanly():
    remote = FakeRemote()
    u, *_ = make(remote, fail_on=PASSWORD_LABEL)
    out = run(u)
    assert out.code == ul.INTERRUPTED and not u.blocked and "you used the keyboard" in out.message
    remote.labels.clear()
    assert run(u).code == ul.UNLOCKED
    assert remote.labels[0] == "Esc"  # whatever was typed is cleared first


def test_not_locked_or_unseen():
    remote = FakeRemote(start="desktop")
    u, *_ = make(remote)
    assert run(u).code == ul.NOT_LOCKED and remote.labels == []
    remote.state = "blind"
    assert run(u).code == ul.CANNOT_SEE


def test_old_incorrect_message_is_dismissed_once():
    remote = FakeRemote(start="incorrect", phrase=True)
    u, *_ = make(remote)
    assert run(u).code == ul.UNLOCKED
    assert remote.labels == ["Enter", PASSWORD_LABEL, "Enter"]


def test_cancel_stops_the_flow():
    remote = FakeRemote(dismiss=())
    u, *_ = make(remote)
    cancel = threading.Event()
    cancel.set()
    assert u.run(TARGET, 3.0, cancel).code == ul.INTERRUPTED


def test_unresponsive_lock_screen_gives_up_without_typing():
    remote = FakeRemote(dismiss=())
    remote.receive = lambda steps, label: remote.labels.append(label)  # nothing reacts
    u, *_ = make(remote)
    out = run(u)
    assert out.code == ul.FAILED and PASSWORD_LABEL not in remote.labels
