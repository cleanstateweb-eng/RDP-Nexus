"""End to end: lock screens drawn like Windows 10/11 draws them, read by Windows' real text
recognition, then classified.  Skipped when this PC has no OCR language installed."""

import random
import threading

import pytest
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from lock_screen import View, classify
from ocr import TextReader

READER = TextReader()
pytestmark = pytest.mark.skipif(not READER.available, reason=f"Windows OCR unavailable: {READER.problem}")

W, H = 1920, 1080


def font(name, size):
    try:
        return ImageFont.truetype(name, size)
    except OSError:
        pytest.skip(f"font {name} not installed")


def background(seed=1, blur=0):
    rnd = random.Random(seed)
    img = Image.new("RGB", (W, H))
    d = ImageDraw.Draw(img)
    for y in range(H):  # a dusk-like gradient...
        d.line([(0, y), (W, y)], fill=(30 + y // 20, 50 + y // 30, 90 + y // 15))
    for _ in range(40):  # ...with soft shapes, like a photo
        x, y, r = rnd.randrange(W), rnd.randrange(H), rnd.randrange(40, 260)
        d.ellipse((x - r, y - r, x + r, y + r), fill=(rnd.randrange(40, 120), rnd.randrange(60, 140), 120))
    return img.filter(ImageFilter.GaussianBlur(12 + blur))


def read(img):
    return classify(READER.read(img))


def test_windows_11_curtain():
    img = background()
    d = ImageDraw.Draw(img)
    d.text((W / 2, 230), "10:42", font=font("seguisb.ttf", 120), fill="white", anchor="mm")
    d.text((W / 2, 340), "Saturday 19 December", font=font("segoeui.ttf", 36), fill="white", anchor="mm")
    assert read(img).view == View.CURTAIN


def test_windows_10_curtain():
    img = background(2)
    d = ImageDraw.Draw(img)
    d.text((80, 700), "10:42", font=font("segoeuil.ttf", 130), fill="white")
    d.text((90, 870), "Saturday, December 19", font=font("segoeuil.ttf", 46), fill="white")
    assert read(img).view == View.CURTAIN


def password_screen(placeholder="Password", extra=("Sign-in options",)):
    img = background(3, blur=20)
    d = ImageDraw.Draw(img)
    d.ellipse((W / 2 - 90, 300, W / 2 + 90, 480), fill=(200, 200, 210))
    d.text((W / 2, 530), "Asar", font=font("segoeui.ttf", 40), fill="white", anchor="mm")
    d.rectangle((W / 2 - 150, 600, W / 2 + 150, 640), fill=(245, 245, 245))
    d.text((W / 2 - 138, 620), placeholder, font=font("segoeui.ttf", 18), fill=(110, 110, 110), anchor="lm")
    for i, text in enumerate(extra):
        d.text((W / 2, 690 + i * 40), text, font=font("segoeui.ttf", 17), fill="white", anchor="mm")
    return img


def test_password_box():
    v = read(password_screen())
    assert v.view == View.PASSWORD and v.phrase and v.lock_like


def test_password_box_local_account_without_wording():
    v = read(password_screen(extra=()))
    assert v.view == View.PASSWORD and v.lock_like


def test_pin_box():
    assert read(password_screen("PIN", ("I forgot my PIN",))).view == View.PIN


def test_ctrl_alt_delete_prompt():
    img = background(4)
    d = ImageDraw.Draw(img)
    d.text((80, 700), "10:42", font=font("segoeuil.ttf", 130), fill="white")
    d.text((90, 870), "Saturday, December 19", font=font("segoeuil.ttf", 46), fill="white")
    d.text((W - 60, H - 50), "Press Ctrl + Alt + Delete to unlock.", font=font("segoeui.ttf", 18), fill="white",
           anchor="rm")
    assert read(img).view == View.CTRL_ALT_DEL


def test_incorrect_password():
    img = background(5, blur=20)
    d = ImageDraw.Draw(img)
    d.text((W / 2, 560), "The password is incorrect. Try again.", font=font("segoeui.ttf", 20), fill="white",
           anchor="mm")
    d.rectangle((W / 2 - 60, 620, W / 2 + 60, 660), fill=(90, 90, 100))
    d.text((W / 2, 640), "OK", font=font("segoeui.ttf", 18), fill="white", anchor="mm")
    assert read(img).view == View.INCORRECT


def test_desktop_with_a_document_is_not_locked():
    img = Image.new("RGB", (W, H), (245, 245, 245))
    d = ImageDraw.Draw(img)
    d.rectangle((0, 0, W, 40), fill=(220, 220, 225))
    d.text((20, 20), "Quarterly report.docx - Word", font=font("segoeui.ttf", 16), fill="black", anchor="lm")
    body = font("segoeui.ttf", 18)
    for i in range(20):
        d.text((200, 100 + i * 40), "The quarterly numbers show steady growth across every region we track",
               font=body, fill="black")
    d.rectangle((0, H - 48, W, H), fill=(32, 32, 32))
    d.text((W - 40, H - 34), "10:42", font=font("segoeui.ttf", 14), fill="white", anchor="rm")
    d.text((W - 40, H - 14), "19-12-2026", font=font("segoeui.ttf", 14), fill="white", anchor="rm")
    assert read(img).view == View.UNLOCKED


def test_web_sign_in_page_is_not_trusted():
    img = Image.new("RGB", (W, H), (250, 250, 250))
    d = ImageDraw.Draw(img)
    d.rectangle((0, 0, W, 80), fill=(230, 230, 235))
    d.text((20, 18), "Sign in to your account", font=font("segoeui.ttf", 15), fill="black", anchor="lm")
    d.text((120, 58), "https://login.example.com/password", font=font("segoeui.ttf", 15), fill="black",
           anchor="lm")
    d.text((W / 2, 400), "Enter password", font=font("seguisb.ttf", 28), fill="black", anchor="mm")
    d.rectangle((W / 2 - 160, 450, W / 2 + 160, 490), outline=(120, 120, 120), width=2)
    d.text((W / 2 - 148, 470), "Password", font=font("segoeui.ttf", 18), fill=(120, 120, 120), anchor="lm")
    v = read(img)
    assert not (v.view in (View.PASSWORD, View.PIN) and v.phrase and v.lock_like)


def test_reader_loaded_on_one_thread_reads_on_another():
    # The panel loads text recognition on a helper thread; the engine reads on its worker thread.
    reader = TextReader()
    loader = threading.Thread(target=lambda: reader.available)
    loader.start()
    loader.join()
    out = {}
    worker = threading.Thread(target=lambda: out.setdefault("view", classify(reader.read(password_screen()))))
    worker.start()
    worker.join()
    assert out["view"].view == View.PASSWORD
