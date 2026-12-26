"""Recognising the Windows lock screen from the text on the remote screen (pure classifier),
and the LockWatcher's capture rules.  No OCR or screen capture happens here: pages are built
by hand with the layout Windows 10/11 lock screens have at 1920x1080."""

import pytest
from PIL import Image

from lock_screen import LockWatcher, View, classify, norm
from ocr import Line, Page, Word
from window_detection import Rect, RdpWindow

W, H = 1920, 1080


def L(text, cx, cy, h=24):
    """A line of text centred at (cx, cy), words laid out left to right."""
    parts = text.split()
    widths = [max(1, len(p)) * h * 0.55 for p in parts]
    gap = h * 0.3
    x = cx - (sum(widths) + gap * (len(parts) - 1)) / 2
    words = []
    for p, wd in zip(parts, widths):
        words.append(Word(p, x, cy - h / 2, wd, h))
        x += wd + gap
    return Line(text, tuple(words))


def page(*lines, w=W, h=H):
    return Page(w, h, tuple(lines))


# --- lock screens ------------------------------------------------------------------------

def test_windows_11_curtain():
    v = classify(page(L("10:42", 960, 220, 110), L("Saturday 19 December", 960, 330, 36)))
    assert v.view == View.CURTAIN and v.locked and v.lock_like


def test_windows_10_curtain_us_date():
    v = classify(page(L("10:42", 250, 760, 120), L("Saturday, December 19", 300, 880, 40)))
    assert v.view == View.CURTAIN


def test_curtain_when_the_clock_was_not_read():
    # Windows' OCR can miss very large thin digits: the date on a quiet screen is enough.
    assert classify(page(L("Saturday, December 19", 300, 880, 40))).view == View.CURTAIN


def test_curtain_with_widgets_and_spotlight_text():
    v = classify(page(L("10:42", 960, 220, 110), L("Saturday 19 December", 960, 330, 36),
                      L("26°C Mostly sunny", 960, 950, 20), L("Like what you see?", 1750, 50, 18)))
    assert v.view == View.CURTAIN


def test_curtain_date_only_with_spotlight_caption_near_the_top():
    v = classify(page(L("Saturday, December 19", 300, 880, 40), L("Like what you see?", 1750, 50, 18)))
    assert v.view == View.CURTAIN and v.lock_like


def test_ctrl_alt_delete_prompt_wins_over_the_clock():
    v = classify(page(L("10:42", 250, 760, 120), L("Saturday, December 19", 300, 880, 40),
                      L("Press Ctrl + Alt + Delete to unlock.", 1650, 1030, 14)))
    assert v.view == View.CTRL_ALT_DEL


def test_password_box_with_account_name_above():
    v = classify(page(L("Asar", 960, 560, 40), L("Password", 880, 640, 18)))
    assert v.view == View.PASSWORD and v.lock_like and not v.phrase
    assert "account name" in v.reason


def test_password_box_with_sign_in_options():
    v = classify(page(L("Asar", 960, 560, 40), L("Password", 880, 640, 18), L("Sign-in options", 960, 720, 18),
                      L("I forgot my password", 960, 760, 16)))
    assert v.view == View.PASSWORD and v.phrase and v.lock_like


def test_domain_lock_screen():
    v = classify(page(L("Asar", 960, 520, 40), L("CONTOSO\\asar", 960, 570, 18), L("Password", 880, 640, 18),
                      L("Sign in to: CONTOSO", 960, 700, 16), L("Other user", 120, 1000, 18)))
    assert v.view == View.PASSWORD and v.phrase


def test_pin_box():
    v = classify(page(L("Asar", 960, 560, 40), L("PIN", 860, 640, 18), L("I forgot my PIN", 960, 720, 16)))
    assert v.view == View.PIN and v.locked


def test_sign_in_screen_with_the_box_already_filled():
    v = classify(page(L("Asar", 960, 560, 40), L("Sign-in options", 960, 720, 18)))
    assert v.view == View.SIGN_IN and v.locked


def test_incorrect_password_message():
    v = classify(page(L("The password is incorrect. Try again.", 960, 560, 20), L("OK", 960, 640, 18)))
    assert v.view == View.INCORRECT and v.locked


def test_welcome_is_busy_not_locked():
    v = classify(page(L("Welcome", 960, 600, 30)))
    assert v.view == View.BUSY and not v.locked


def test_ctrl_alt_delete_options_screen():
    v = classify(page(*(L(t, 960, 400 + i * 50, 22) for i, t in enumerate(
        ("Lock", "Switch user", "Sign out", "Change a password", "Task Manager", "Cancel")))))
    assert v.view == View.SECURITY and not v.locked


def test_options_screen_with_items_hidden_by_policy():
    # Work PCs often hide Task Manager and Change a password.
    v = classify(page(*(L(t, 960, 450 + i * 50, 22) for i, t in enumerate(("Lock", "Switch user", "Sign out",
                                                                          "Cancel")))))
    assert v.view == View.SECURITY and not v.locked


def test_two_menu_words_are_not_the_options_screen():
    v = classify(page(L("Sign out", 1800, 120, 14), L("Cancel", 960, 700, 18)))
    assert v.view != View.SECURITY


def test_work_pc_lock_screen_without_clock_screen_or_wording():
    # Windows 11 domain PC at 1920x1080: round picture (read as "O"), name, empty box, nothing else.
    v = classify(page(L("O", 968, 432, 78), L("Asar S, CONTOSO", 952, 670, 42), L("password", 829, 766, 30)))
    assert v.view == View.PASSWORD and v.lock_like and not v.phrase


# --- things that must NOT be taken for the lock screen -----------------------------------------

def test_busy_desktop_is_not_locked():
    lines = [L("lorem ipsum dolor sit amet consectetur", 600, 100 + i * 40, 16) for i in range(10)]
    v = classify(page(*lines))
    assert v.view == View.UNLOCKED and "normal desktop" in v.reason


def test_web_sign_in_page_is_not_a_trusted_password_box():
    # A sign-in page in a remote browser: tab title and address bar along the top edge.
    v = classify(page(L("Sign in to your account - Microsoft Edge", 300, 15, 14),
                      L("login.microsoftonline.com", 400, 55, 14),
                      L("Enter password", 960, 380, 28), L("Password", 880, 450, 18),
                      L("Forgot my password", 900, 520, 16), L("Sign in", 1100, 600, 18)))
    assert v.view == View.PASSWORD          # it does look like one...
    assert not v.lock_like and not v.phrase  # ...but nothing proves it is the Windows lock screen


def test_desktop_with_taskbar_clock_is_not_lock_like():
    v = classify(page(L("Recycle Bin", 60, 120, 14), L("10:42", 1850, 1050, 14), L("19-12-2026", 1850, 1068, 12)))
    assert v.view == View.UNLOCKED and not v.lock_like


def test_a_date_inside_an_app_is_not_the_curtain():
    v = classify(page(L("Calendar - Outlook", 200, 15, 14), L("Saturday, December 19", 600, 300, 30),
                      L("Team sync", 600, 400, 18)))
    assert v.view == View.UNLOCKED


def test_small_password_text_off_centre_is_not_a_box():
    v = classify(page(L("Settings", 100, 200, 30), L("Password", 150, 300, 18)))
    assert v.view == View.UNLOCKED


def test_nothing_readable():
    assert classify(page()).view == View.UNLOCKED
    assert classify(None).view == View.UNKNOWN


@pytest.mark.parametrize("raw, expected", [
    ("Sign—in options", "sign-in options"),
    ("  I forgot my PIN. ", "i forgot my pin"),
    ("Press Ctrl+Alt+Delete to unlock.", "press ctrl+alt+delete to unlock"),
])
def test_norm(raw, expected):
    assert norm(raw) == expected


# --- LockWatcher: how the remote screen is captured --------------------------------------------

TARGET = RdpWindow(42, 7, "mstsc.exe", "TscShellContainerClass", "host - Remote Desktop Connection", True)
AREA = Rect(100, 100, 1060, 640)


class Inspector:
    def __init__(self, foreground=True):
        self.foreground = foreground

    def input_area(self, target):
        return AREA

    def is_foreground(self, target):
        return self.foreground


class Reader:
    def __init__(self, result=None):
        self.result = result if result is not None else page()
        self.reads = 0
        self.available = True
        self.problem = ""

    def read(self, image):
        self.reads += 1
        return self.result


def busy_image(seed=0):
    img = Image.new("L", (AREA.width, AREA.height), 30)
    for i in range(0, AREA.width, 40):
        img.paste(255, (i, (i * 7 + seed) % 300, i + 20, (i * 7 + seed) % 300 + 20))
    return img


def test_front_capture_masks_rdp_nexus_own_panel():
    grabbed = []

    def grab(box):
        grabbed.append(box)
        return Image.new("L", (AREA.width, AREA.height), 200)

    reader = Reader()
    seen = {}
    reader.read = lambda img: seen.setdefault("img", img) and page()
    lw = LockWatcher(Inspector(), reader, grab=grab, own_rects=lambda: [Rect(900, 100, 1100, 200)])
    lw.look(TARGET)
    assert grabbed == [(100, 100, 1060, 640)]
    img = seen["img"]
    assert img.getpixel((850, 50)) == 0 and img.getpixel((10, 10)) == 200  # panel blacked out, rest kept


def test_silent_look_uses_print_window_when_rdp_is_behind_other_windows():
    img = busy_image()
    shot = (50, 50, 1200, 700, img.convert("RGBA").resize((1200, 700)).tobytes("raw", "BGRA"))
    reader = Reader(page(L("Saturday, December 19", 300, 400, 30)))
    lw = LockWatcher(Inspector(foreground=False), reader, grab=lambda box: pytest.fail("no screen grab"),
                     print_window=lambda hwnd: shot, own_rects=lambda: [], is_iconic=lambda hwnd: False)
    v = lw.look_silently(TARGET)
    assert v is not None and v.view == View.CURTAIN and reader.reads == 1


def test_silent_look_cannot_see_a_minimized_or_blank_window():
    reader = Reader()
    lw = LockWatcher(Inspector(foreground=False), reader, print_window=lambda hwnd: pytest.fail("not drawn"),
                     own_rects=lambda: [], is_iconic=lambda hwnd: True)
    assert lw.look_silently(TARGET) is None
    blank = (100, 100, AREA.width, AREA.height, bytes(AREA.width * AREA.height * 4))
    lw = LockWatcher(Inspector(foreground=False), reader, print_window=lambda hwnd: blank,
                     own_rects=lambda: [], is_iconic=lambda hwnd: False)
    assert lw.look_silently(TARGET) is None and reader.reads == 0


def test_silent_look_reuses_its_verdict_while_the_screen_is_unchanged():
    t = [0.0]
    frames = [busy_image(0)]
    reader = Reader(page(L("Saturday, December 19", 300, 400, 30)))
    lw = LockWatcher(Inspector(), reader, grab=lambda box: frames[0], own_rects=lambda: [], clock=lambda: t[0])
    assert lw.look_silently(TARGET).view == View.CURTAIN
    t[0] = 60
    assert lw.look_silently(TARGET).view == View.CURTAIN and reader.reads == 1  # same frame: cached
    frames[0] = busy_image(150)
    lw.look_silently(TARGET)
    assert reader.reads == 2  # the screen changed: read again
    t[0] = 1000
    lw.look_silently(TARGET)
    assert reader.reads == 3  # too old: read again
    lw.forget()
    lw.look_silently(TARGET)
    assert reader.reads == 4
