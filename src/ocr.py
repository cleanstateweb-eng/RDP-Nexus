"""Read the text on the remote screen with Windows' own text recognition (Windows.Media.Ocr).

Used only to recognise the Windows lock screen inside the RDP window (lock_screen.py).
Recognition runs on this PC, offline, on a frame kept in memory; nothing is saved and
the recognised text is never logged.

The WinRT bindings are imported lazily: if they or an OCR language are missing, the
reader reports why and auto-unlock is simply unavailable; the rest of RDP Nexus works.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from dataclasses import dataclass

log = logging.getLogger(__name__)

MAX_WIDTH = 2560  # wider frames are scaled down (text on very large screens stays legible)


@dataclass(frozen=True)
class Word:
    text: str
    x: float
    y: float
    w: float
    h: float


@dataclass(frozen=True)
class Line:
    text: str
    words: tuple[Word, ...]

    @property
    def left(self) -> float:
        return min(w.x for w in self.words) if self.words else 0.0

    @property
    def top(self) -> float:
        return min(w.y for w in self.words) if self.words else 0.0

    @property
    def right(self) -> float:
        return max(w.x + w.w for w in self.words) if self.words else 0.0

    @property
    def bottom(self) -> float:
        return max(w.y + w.h for w in self.words) if self.words else 0.0

    @property
    def cx(self) -> float:
        return (self.left + self.right) / 2

    @property
    def cy(self) -> float:
        return (self.top + self.bottom) / 2

    @property
    def height(self) -> float:
        return max((w.h for w in self.words), default=0.0)


@dataclass(frozen=True)
class Page:
    """Text found on one frame; coordinates are pixels of that frame."""
    width: int
    height: int
    lines: tuple[Line, ...]

    @property
    def word_count(self) -> int:
        return sum(len(line.words) for line in self.lines)


class TextReader:
    def __init__(self):
        self._lock = threading.Lock()
        self._engine = None
        self._problem: str | None = None
        self._tried = False
        self._api = None

    def _load(self) -> None:
        if self._tried:
            return
        try:
            self._load_engine()
        finally:
            self._tried = True  # set last, so lock-free readers never see a half-finished load

    def _load_engine(self) -> None:
        try:
            from winrt.windows.globalization import Language
            from winrt.windows.graphics.imaging import BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap
            from winrt.windows.media.ocr import OcrEngine
            from winrt.windows.storage.streams import DataWriter
        except Exception as exc:  # ImportError, or a WinRT failure on very old Windows
            self._problem = "Windows text recognition could not be loaded"
            log.warning("OCR unavailable: %s", exc)
            return
        engine = None
        try:
            # Lock-screen wording is matched in English, so prefer an English recognizer.
            tags = [lang.language_tag for lang in OcrEngine.available_recognizer_languages]
            english = next((t for t in tags if t.lower() == "en-us"), None) or \
                next((t for t in tags if t.lower().startswith("en")), None)
            if english:
                engine = OcrEngine.try_create_from_language(Language(english))
            if engine is None:
                engine = OcrEngine.try_create_from_user_profile_languages()
        except Exception as exc:
            log.warning("OCR engine could not be created: %s", exc)
        if engine is None:
            self._problem = ("Windows text recognition has no language installed "
                             "(Settings → Time & language → Language: add English)")
            return
        self._engine = engine
        self._api = (BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap, DataWriter)
        log.info("Text recognition ready (%s)", engine.recognizer_language.language_tag)

    def _ensure_loaded(self) -> None:
        if not self._tried:  # after the first load these are plain reads: never wait for a recognition
            with self._lock:
                self._load()

    @property
    def available(self) -> bool:
        self._ensure_loaded()
        return self._engine is not None

    @property
    def problem(self) -> str:
        self._ensure_loaded()
        return self._problem or ""

    def read(self, image) -> Page | None:
        """Recognise the text in a PIL image.  None if recognition is unavailable or failed."""
        with self._lock:
            self._load()
            if self._engine is None:
                return None
            alpha_mode, pixel_format, software_bitmap, data_writer = self._api
            gray = image.convert("L")
            scale = 1.0
            if gray.width > MAX_WIDTH:
                scale = MAX_WIDTH / gray.width
                gray = gray.resize((MAX_WIDTH, max(1, round(gray.height * scale))))
            try:
                writer = data_writer()
                writer.write_bytes(gray.tobytes())
                bitmap = software_bitmap.create_copy_from_buffer(
                    writer.detach_buffer(), pixel_format.GRAY8, gray.width, gray.height, alpha_mode.IGNORE)
                engine = self._engine

                async def recognize():
                    return await engine.recognize_async(bitmap)

                result = asyncio.run(recognize())
            except Exception as exc:
                log.warning("Text recognition failed: %s", exc)
                return None
            inv = 1.0 / scale
            lines = []
            for line in result.lines:
                words = tuple(Word(wd.text, wd.bounding_rect.x * inv, wd.bounding_rect.y * inv,
                                   wd.bounding_rect.width * inv, wd.bounding_rect.height * inv)
                              for wd in line.words)
                if words:
                    lines.append(Line(line.text, words))
            return Page(image.width, image.height, tuple(lines))
