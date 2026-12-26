"""Recognise the Windows lock screen inside the RDP window.

RDP only sends pictures, so the remote lock state can't be asked for: it is read
off the screen.  A frame of the remote session is passed through Windows' own text
recognition (ocr.py) and the text and its layout are matched against the screens
Windows shows while a session is locked:

* CURTAIN       the big clock and date ("10:42 / Saturday, 19 December")
* CTRL_ALT_DEL  "Press Ctrl + Alt + Delete to unlock"
* PASSWORD/PIN  the sign-in screen with an empty "Password" (or "PIN") box, centred,
                with the account name above it or Windows sign-in wording
                ("Sign-in options", "I forgot my password", "Other user", ...)
* SIGN_IN       Windows sign-in wording, but no empty box (e.g. something was typed)
* INCORRECT     "The password is incorrect. Try again."
* BUSY          "Welcome", "Please wait", "Locking"
* SECURITY      the Ctrl+Alt+Delete options screen (Lock / Switch user / Sign out / Task Manager)

Two independent pieces of evidence are reported with every result so the unlocker
can be strict about when it types the password: `lock_like` (the layout of a lock
screen: little text, nothing along the top edge, no taskbar clock) and `phrase`
(Windows sign-in wording).  A busy screen (more than MAX_WORDS words) is never a
lock screen.  Recognised text is used for this decision only: never logged or kept.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from enum import Enum

from PIL import Image, ImageChops, ImageDraw, ImageGrab, ImageStat

import winapi as w
from ocr import Line, Page, TextReader
from screen_watch import own_window_rects
from window_detection import RdpWindow, WindowInspector


class View(str, Enum):
    UNLOCKED = "unlocked"
    CURTAIN = "curtain"
    CTRL_ALT_DEL = "ctrl_alt_del"
    PASSWORD = "password"
    PIN = "pin"
    SIGN_IN = "sign_in"
    INCORRECT = "incorrect"
    BUSY = "busy"
    SECURITY = "security"
    UNKNOWN = "unknown"


LOCKED_VIEWS = frozenset({View.CURTAIN, View.CTRL_ALT_DEL, View.PASSWORD, View.PIN, View.SIGN_IN, View.INCORRECT})
BOX_VIEWS = frozenset({View.PASSWORD, View.PIN})

DESCRIPTIONS = {
    View.UNLOCKED: "not locked",
    View.CURTAIN: "lock screen (clock)",
    View.CTRL_ALT_DEL: "lock screen (asks for Ctrl+Alt+Delete)",
    View.PASSWORD: "lock screen (password box)",
    View.PIN: "lock screen (PIN box)",
    View.SIGN_IN: "sign-in screen",
    View.INCORRECT: "sign-in screen says the password is incorrect",
    View.BUSY: "signing in / please wait",
    View.SECURITY: "Ctrl+Alt+Delete options screen",
    View.UNKNOWN: "can't see the remote screen",
}

MAX_WORDS = 45          # a lock screen never shows more text than this (clock, date, widgets, links)
LOCK_LIKE_WORDS = 25

_WEEKDAY = r"(?:mon|tue|tues|wed|wednes|thu|thur|thurs|fri|sat|satur|sun)(?:day)?"
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*"
_DAY = r"\d{1,2}(?:st|nd|rd|th)?"
DATE_RE = re.compile(rf"^{_WEEKDAY},?\s+(?:{_DAY}\s+{_MONTH}|{_MONTH}\s+{_DAY})(?:,?\s+\d{{4}})?$")
TIME_RE = re.compile(r"^\d{1,2}\s?[:.]\s?\d{2}(?:\s?[ap]\.?\s?m)?$")
NUM_DATE_RE = re.compile(r"^\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}$")
CAD_RE = re.compile(r"ctrl\s*\+?\s*alt\s*\+?\s*del(?:ete)?\b")
INCORRECT_RE = re.compile(r"\b(?:password|pin|user name)\b.*\bincorrect\b|\bincorrect\b.*\btry again\b")
PHRASES = ("sign-in options", "sign in options", "i forgot my password", "i forgot my pin", "reset password",
           "other user", "another domain", "sign in to:")
PHRASE_LINES = frozenset({"locked", "this pc is locked", "this computer is locked"})
BUSY_LINES = frozenset({"welcome", "please wait", "locking", "preparing windows", "signing in", "signing out"})
# Ctrl+Alt+Delete options screen; work PCs often hide some of these by policy (Task Manager, Change a password)
SECURITY_LINES = frozenset({"lock", "switch user", "sign out", "change a password", "task manager", "cancel"})
SPOTLIGHT = ("like what you see", "learn more about this picture")  # Windows Spotlight captions on the lock screen
PLACEHOLDERS = {"password": View.PASSWORD, "pin": View.PIN}

_TRANSLATE = str.maketrans({"—": "-", "–": "-", "‐": "-", "‑": "-", "’": "'"})


def norm(text: str) -> str:
    t = text.translate(_TRANSLATE).lower()
    t = re.sub(r"[^\w\s:+'.\-/]", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t.rstrip(".").strip()


@dataclass(frozen=True)
class LockView:
    view: View
    reason: str
    words: int = 0
    lock_like: bool = False   # lock-screen layout: little text, none along the top edge, no taskbar clock
    phrase: bool = False      # Windows sign-in wording was seen

    @property
    def locked(self) -> bool:
        return self.view in LOCKED_VIEWS

    def describe(self) -> str:
        return DESCRIPTIONS[self.view]


UNKNOWN_VIEW = LockView(View.UNKNOWN, "can't see the remote screen")


def _is_taskbar_clock(line: Line, n: str, w_: int, h_: int) -> bool:
    return (TIME_RE.match(n) or NUM_DATE_RE.match(n)) is not None and line.cx > 0.8 * w_ and line.cy > 0.9 * h_


def classify(page: Page | None) -> LockView:
    """What the remote screen shows, from the text recognised on it.  Pure function."""
    if page is None:
        return UNKNOWN_VIEW
    width, height = max(1, page.width), max(1, page.height)
    words = page.word_count
    if words == 0:
        return LockView(View.UNLOCKED, "no text on the remote screen", 0)
    if words > MAX_WORDS:
        return LockView(View.UNLOCKED, f"{words} words on screen: a normal desktop", words)

    lines = [(line, norm(line.text)) for line in page.lines]
    joined = " | ".join(n for _l, n in lines)
    taskbar = any(_is_taskbar_clock(line, n, width, height) for line, n in lines)
    top_text = any(line.cy < 0.07 * height and not any(s in n for s in SPOTLIGHT) for line, n in lines)
    lock_like = words <= LOCK_LIKE_WORDS and not top_text and not taskbar
    phrases = [p for p in PHRASES if p in joined] + [n for _l, n in lines if n in PHRASE_LINES]
    phrase = bool(phrases)

    def result(view: View, reason: str) -> LockView:
        return LockView(view, reason, words, lock_like, phrase)

    if any(INCORRECT_RE.search(n) for _l, n in lines):
        return result(View.INCORRECT, "says the password is incorrect")
    options = {n for _l, n in lines if n in SECURITY_LINES}
    if ("task manager" in joined and ("sign out" in joined or "switch user" in joined)) or \
            (len(options) >= 3 and ("sign out" in options or "switch user" in options)):
        return result(View.SECURITY, "shows Lock / Switch user / Sign out / Task Manager")
    if words <= 30 and any(CAD_RE.search(n) for _l, n in lines):
        return result(View.CTRL_ALT_DEL, "asks for Ctrl+Alt+Delete")

    box = next((line for line, n in lines if n in PLACEHOLDERS
                and 0.3 * width <= line.cx <= 0.7 * width and 0.3 * height <= line.cy <= 0.9 * height), None)
    if box is not None:
        kind = PLACEHOLDERS[norm(box.text)]
        account = next((line for line, n in lines
                        if line is not box and len(line.words) <= 6 and n not in PLACEHOLDERS
                        and not any(p in n for p in PHRASES) and not TIME_RE.match(n) and not DATE_RE.match(n)
                        and abs(line.cx - width / 2) <= 0.1 * width
                        and line.bottom <= box.top and box.top - line.bottom <= 0.3 * height), None)
        if phrase or account is not None:
            evidence = []
            if account is not None:
                evidence.append("account name above it")
            if phrase:
                evidence.append("Windows sign-in wording")
            what = "password" if kind == View.PASSWORD else "PIN"
            return result(kind, f"empty {what} box with the {' and '.join(evidence)}")
    if phrase and (lock_like or words <= 30):
        return result(View.SIGN_IN, "Windows sign-in wording, no empty password box")

    date = any(DATE_RE.match(n) and len(line.words) <= 6 for line, n in lines)
    clock = any(TIME_RE.match(n) and line.height >= 0.045 * height and not _is_taskbar_clock(line, n, width, height)
                for line, n in lines)
    if (date and clock) or (date and lock_like and words <= 20) or (clock and lock_like and words <= 8):
        return result(View.CURTAIN, "big clock and date" if date and clock else ("date" if date else "big clock"))
    if words <= 10 and any(n in BUSY_LINES for _l, n in lines):
        return result(View.BUSY, "Welcome / Please wait")
    return result(View.UNLOCKED, f"no lock screen ({words} words on screen)")


# --- looking at the RDP window ---------------------------------------------------------------

THUMB = (160, 90)


def _thumb(img):
    return img.convert("L").resize(THUMB)


def _changed_percent(a, b) -> float:
    if a is None or b is None or a.size != b.size:
        return 100.0
    mask = ImageChops.difference(a, b).point(lambda v: 255 if v > 24 else 0)
    return mask.histogram()[255] * 100.0 / (a.size[0] * a.size[1])


class LockWatcher:
    """Captures the remote screen from the RDP window and classifies it.

    `look` is for the moment the RDP window is the active window (a plain screen capture of
    its area, with RDP Nexus's own panel masked out).  `look_silently` never changes focus: it
    uses the screen when the RDP window is in front, otherwise PrintWindow (which renders the
    window even while other windows cover it).  A minimized RDP window can't be seen: the
    Remote Desktop client stops drawing the remote screen while minimized.
    """

    CACHE_S = 300.0       # reuse a silent verdict while the screen hasn't changed, for at most this long
    SAME_FRAME = 1.0      # % of thumbnail pixels that may differ for "the screen hasn't changed"

    def __init__(self, inspector: WindowInspector, reader: TextReader, grab=None, print_window=None,
                 own_rects=None, is_iconic=None, clock=time.monotonic):
        self.inspector = inspector
        self.reader = reader
        self._grab = grab or (lambda box: ImageGrab.grab(bbox=box, all_screens=True))
        self._print_window = print_window or w.print_window_bgra
        self._own_rects = own_rects or (lambda: own_window_rects(inspector))
        self._is_iconic = is_iconic or (lambda hwnd: bool(w.IsIconic(hwnd)))
        self._clock = clock
        self._cache: tuple[object, LockView, float] | None = None

    @property
    def available(self) -> bool:
        return self.reader.available

    @property
    def problem(self) -> str:
        return self.reader.problem

    def capture_front(self, target: RdpWindow):
        area = self.inspector.input_area(target)
        if area is None:
            return None
        try:
            img = self._grab((area.left, area.top, area.right, area.bottom)).convert("L")
            draw = ImageDraw.Draw(img)
            for r in self._own_rects():
                cut = r.intersect(area)
                if cut is not None:
                    draw.rectangle((cut.left - area.left, cut.top - area.top,
                                    cut.right - area.left, cut.bottom - area.top), fill=0)
            return img
        except Exception:
            return None  # capture blocked (e.g. this PC's secure desktop)

    def capture_behind(self, target: RdpWindow):
        if self._is_iconic(target.hwnd):
            return None
        area = self.inspector.input_area(target)
        if area is None:
            return None
        shot = self._print_window(target.hwnd)
        if shot is None:
            return None
        left, top, width, height, bgra = shot
        try:
            img = Image.frombuffer("RGBA", (width, height), bgra, "raw", "BGRA", 0, 1)
            img = img.crop((area.left - left, area.top - top, area.right - left, area.bottom - top)).convert("L")
        except Exception:
            return None
        if ImageStat.Stat(img.resize(THUMB)).stddev[0] < 2.0:
            return None  # blank: the client is not drawing (or PrintWindow got nothing)
        return img

    def _classify(self, img) -> LockView:
        if img is None:
            return UNKNOWN_VIEW
        return classify(self.reader.read(img))

    def look(self, target: RdpWindow) -> LockView:
        """The RDP window is in front: what does the remote screen show right now?"""
        return self.judge(self.capture_front(target))

    def judge(self, img) -> LockView:
        """Classify a picture taken with capture_front, possibly a moment ago (so the reading,
        which can take a second on a busy screen, can happen after the RDP window went back)."""
        view = self._classify(img)
        if img is not None and view.view != View.UNKNOWN:
            self._cache = (_thumb(img), view, self._clock())
        return view

    def look_silently(self, target: RdpWindow) -> LockView | None:
        """Without changing focus; None when the remote screen can't be seen right now."""
        img = self.capture_front(target) if self.inspector.is_foreground(target) else self.capture_behind(target)
        if img is None:
            return None
        thumb = _thumb(img)
        if self._cache is not None:
            old_thumb, old_view, when = self._cache
            if self._clock() - when < self.CACHE_S and _changed_percent(thumb, old_thumb) < self.SAME_FRAME:
                return old_view
        view = self._classify(img)
        if view.view == View.UNKNOWN:
            return None
        self._cache = (thumb, view, self._clock())
        return view

    def forget(self) -> None:
        self._cache = None
