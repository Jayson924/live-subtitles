"""Reads the text in a chosen screen area with Windows' own OCR and translates what is new."""

import asyncio
import collections
import re
import threading
import time
from dataclasses import dataclass

import numpy as np

from translators import ClaudeTranslator, TranslationError

CHECK_SECONDS = 0.4
# A video or blinking cursor never settles, so a changing area is still read this often.
RESTLESS_SECONDS = 1.5
# Windows reads small interface text far better enlarged, and smoothly: blocky edges cost accuracy.
ENLARGE = 2
EDGE_PIXELS = 3
MAX_BLOCKS = 40
MAX_BLOCK_CHARACTERS = 1500
REMEMBERED_BLOCKS = 3000
# With no language chosen, each installed one reads the area and the best reading wins.
MAX_AUTO_LANGUAGES = 4
LAST_LATIN_LETTER = 0x24F
# Scrolling swaps text and background, a strong change; a hover highlight only shifts a row's shade.
STRONG_CHANGE = 48
MOVED_SHARE = 0.01
# A block this close to where one stood before the last small change is the same block, reread.
SAME_PLACE_PIXELS = 3
COMPARE_EVERY = 97
NO_LANGUAGE_MESSAGE = "Windows has no text-reading language installed."
# These scripts are written without spaces, but the OCR puts one between every character.
SPACELESS = re.compile(r"(?<=[\u3040-\u30ff\u4e00-\u9fff])\s+(?=[\u3040-\u30ff\u4e00-\u9fff])")


@dataclass
class Word:
    text: str
    left: float
    right: float
    top: float
    bottom: float


@dataclass
class Line:
    words: list[Word]

    @property
    def text(self) -> str:
        return SPACELESS.sub("", " ".join(word.text for word in self.words)).strip()

    @property
    def left(self) -> float:
        return self.words[0].left

    @property
    def right(self) -> float:
        return max(word.right for word in self.words)

    @property
    def top(self) -> float:
        return min(word.top for word in self.words)

    @property
    def bottom(self) -> float:
        return max(word.bottom for word in self.words)

    @property
    def height(self) -> float:
        return float(np.median([word.bottom - word.top for word in self.words]))


def languages() -> list[dict]:
    from winrt.windows.media.ocr import OcrEngine

    return [
        {"code": language.language_tag, "name": language.display_name}
        for language in OcrEngine.available_recognizer_languages
    ]


def _other_script(text: str) -> int:
    return sum(ch.isalpha() and ord(ch) > LAST_LATIN_LETTER for ch in text)


def _read_lines(pixels: np.ndarray, tag: str) -> list[Line]:
    """Returns the lines of text in a BGRA picture, positioned in the picture's own pixels."""
    from PIL import Image
    from winrt.windows.globalization import Language
    from winrt.windows.graphics.imaging import BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap
    from winrt.windows.media.ocr import OcrEngine
    from winrt.windows.storage.streams import DataWriter

    installed = list(OcrEngine.available_recognizer_languages)
    latin = next((language for language in installed if language.script == "Latn"), None)
    choices = [Language(tag)] if tag else installed[:MAX_AUTO_LANGUAGES]
    if latin and all(choice.language_tag != latin.language_tag for choice in choices):
        choices.append(latin)
    engines = [(choice, OcrEngine.try_create_from_language(choice)) for choice in choices]
    engines = [(choice, engine) for choice, engine in engines if engine]
    if not engines:
        raise TranslationError(NO_LANGUAGE_MESSAGE)

    height, width = pixels.shape[:2]
    picture = Image.frombuffer("RGBA", (width, height), pixels.tobytes(), "raw", "BGRA", 0, 1)
    picture = picture.resize((width * ENLARGE, height * ENLARGE), Image.BICUBIC)
    writer = DataWriter()
    writer.write_bytes(picture.tobytes("raw", "BGRA"))
    bitmap = SoftwareBitmap.create_copy_from_buffer(
        writer.detach_buffer(), BitmapPixelFormat.BGRA8, picture.width, picture.height, BitmapAlphaMode.IGNORE
    )
    readings = {
        choice.language_tag: _lines(asyncio.run(_recognize(engine, bitmap))) for choice, engine in engines
    }
    if tag:
        best = tag
    else:
        # Ties go to the first language, which is the one Windows itself is set to.
        best = max(readings, key=lambda language: _reading_score(readings[language]))
    lines = readings[best]
    if latin and best != latin.language_tag:
        _take_latin_words(lines, readings[latin.language_tag])
    return lines


def _reading_score(lines: list[Line]) -> int:
    """Scores a reading by its non-Latin letters: the wrong language's reader turns those into Latin junk."""
    text = "".join(line.text for line in lines)
    other = _other_script(text)
    return other if other >= 0.1 * sum(ch.isalpha() for ch in text) else 0


def _take_latin_words(lines: list[Line], latin_lines: list[Line]) -> None:
    """Gives all-Latin lines, such as names and dates, the Latin reader's version: other readers garble them."""
    latin_words = [word for line in latin_lines for word in line.words]
    for line in lines:
        # Mixed lines stay as read: next to another script the Latin reader is the one that slips.
        if _other_script(line.text):
            continue
        inside = [
            word for word in latin_words
            if line.left - 2 <= (word.left + word.right) / 2 <= line.right + 2
            and line.top <= (word.top + word.bottom) / 2 <= line.bottom
        ]
        if inside:
            line.words = sorted(inside, key=lambda word: word.left)


def _lines(result) -> list[Line]:
    lines = []
    for line in result.lines:
        words = [
            Word(
                text=word.text,
                left=word.bounding_rect.x / ENLARGE,
                right=(word.bounding_rect.x + word.bounding_rect.width) / ENLARGE,
                top=word.bounding_rect.y / ENLARGE,
                bottom=(word.bounding_rect.y + word.bounding_rect.height) / ENLARGE,
            )
            for word in line.words
        ]
        if words:
            lines.append(Line(words))
    return lines


async def _recognize(engine, bitmap):
    return await engine.recognize_async(bitmap)


def _blocks(lines: list[Line], area_height: int) -> list[dict]:
    """Joins wrapped lines into paragraphs, top to bottom, leaving out text cut off by the area's edge."""
    whole = [line for line in lines if line.top > EDGE_PIXELS and line.bottom < area_height - EDGE_PIXELS]
    paragraphs: list[list[Line]] = []
    for line in sorted(whole, key=lambda line: (line.top, line.left)):
        for paragraph in reversed(paragraphs):
            last = paragraph[-1]
            same_size = 0.75 <= line.height / last.height <= 1.33
            aligned = abs(line.left - paragraph[0].left) <= last.height
            follows = -0.2 * last.height <= line.top - last.bottom <= 0.9 * last.height
            if same_size and aligned and follows:
                paragraph.append(line)
                break
        else:
            paragraphs.append([line])
    blocks = []
    for paragraph in paragraphs:
        text = SPACELESS.sub("", " ".join(line.text for line in paragraph))[:MAX_BLOCK_CHARACTERS]
        if sum(ch.isalpha() for ch in text) < 2:
            continue
        blocks.append({
            "source": text,
            # Where the paragraph sits in the area, so its translation can be drawn beside it.
            "left": round(min(line.left for line in paragraph)),
            "top": round(paragraph[0].top),
            "right": round(max(line.right for line in paragraph)),
            "bottom": round(paragraph[-1].bottom),
            "last_right": round(paragraph[-1].right),
            "last_top": round(paragraph[-1].top),
            "line_height": round(float(np.median([line.height for line in paragraph]))),
        })
    return blocks[:MAX_BLOCKS]


class ScreenReader:
    def __init__(self, settings: dict, publish, get_api_key):
        self.settings = settings
        self._publish = publish
        self._get_api_key = get_api_key
        self.status = {"running": False, "message": ""}
        self.blocks: list[dict] = []
        self.moving = False
        self.paused = False
        self._area: dict | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._claude = None
        self._claude_key = None
        self._remembered: collections.OrderedDict = collections.OrderedDict()
        self._remembered_target = ""
        self._reread = threading.Event()

    def set_area(self, left: int, top: int, width: int, height: int) -> None:
        self._area = {"left": left, "top": top, "width": max(1, width), "height": max(1, height)}

    def start(self) -> None:
        if self.status["running"]:
            return
        self._stop = threading.Event()
        self.paused = False
        self._set_status(True, "")
        self._thread = threading.Thread(target=self._run, args=(self._stop,), daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
        self._thread = None
        self._show([])
        self._set_moving(False)
        self._set_status(False, "")

    def settings_changed(self, keys: set) -> None:
        if keys & {"screen_lang", "target_lang"}:
            self._reread.set()

    def _set_status(self, running: bool, message: str) -> None:
        if self.status != {"running": running, "message": message}:
            self.status = {"running": running, "message": message}
            self._publish("screen_status", self.status)

    def _set_moving(self, moving: bool) -> None:
        """Tells the windows that the text has moved, so translations pinned to old positions hide."""
        if self.moving != moving:
            self.moving = moving
            self._publish("screen_moving", {"moving": moving})

    def _show(self, blocks: list[dict]) -> None:
        if blocks != self.blocks:
            self.blocks = blocks
            self._publish("screen", {"blocks": blocks})

    def _run(self, stop: threading.Event) -> None:
        import mss

        try:
            with mss.MSS() as screen:
                latest = read = None
                changing_since = 0.0
                scrolled = True
                while not stop.wait(CHECK_SECONDS):
                    # Paused, the frame is visible to screenshots, so reading would pick up its own labels.
                    if not self._area or self.paused:
                        continue
                    shot = screen.grab(self._area)
                    picture = bytes(shot.bgra)
                    if self._reread.is_set():
                        self._reread.clear()
                        read = None
                    if picture == read:
                        self._set_moving(False)
                        continue
                    if _moved(picture, read):
                        scrolled = True
                        self._set_moving(True)
                    now = time.monotonic()
                    if picture != latest:
                        # Mid-scroll pictures are skipped; reading waits until two in a row match.
                        changing_since = changing_since or now
                        latest = picture
                        if now - changing_since < RESTLESS_SECONDS:
                            continue
                    changing_since = 0.0
                    read = picture
                    pixels = np.frombuffer(picture, dtype=np.uint8).reshape(shot.height, shot.width, 4)
                    self._translate_area(pixels, scrolled)
                    scrolled = False
                    self._set_moving(False)
        except Exception as error:
            if not stop.is_set():
                self._show([])
                self._set_status(False, f"Screen translation stopped: {error}")

    def _translate_area(self, pixels: np.ndarray, scrolled: bool) -> None:
        # Text that stayed put keeps its translation on screen even if it is read differently this time.
        standing = [] if scrolled else [block for block in self.blocks if block["text"]]
        target = self.settings["target_lang"]
        if target != self._remembered_target:
            self._remembered.clear()
            self._remembered_target = target
        try:
            blocks = _blocks(_read_lines(pixels, self.settings["screen_lang"]), pixels.shape[0])
        except TranslationError as error:
            return self._set_status(True, str(error))
        self._show(self._view(blocks, standing))
        self._set_moving(False)
        # Text seen before, such as after scrolling back up, costs no new request.
        new = list(dict.fromkeys(b["source"] for b in blocks if b["source"] not in self._remembered))
        if not new:
            return self._set_status(True, "")
        try:
            api_key = self._get_api_key()
            if self._claude is None or api_key != self._claude_key:
                self._claude = ClaudeTranslator(api_key)
                self._claude_key = api_key
            translations = self._claude.translate_blocks(new, target)
        except TranslationError as error:
            return self._set_status(True, str(error))
        for text, translation in zip(new, translations):
            self._remembered[text] = translation
        while len(self._remembered) > REMEMBERED_BLOCKS:
            self._remembered.popitem(last=False)
        self._show(self._view(blocks))
        self._set_status(True, "")

    def _view(self, blocks: list[dict], standing: list[dict] = ()) -> list[dict]:
        """Adds each block's translation; an empty one that is not pending means it needs none."""
        view = []
        for block in blocks:
            pending = block["source"] not in self._remembered
            text = self._remembered.get(block["source"], "")
            if pending:
                # Until the new answer arrives, the translation already shown at this spot stays up.
                text = next((
                    old["text"] for old in standing
                    if abs(old["left"] - block["left"]) <= SAME_PLACE_PIXELS
                    and abs(old["top"] - block["top"]) <= SAME_PLACE_PIXELS
                ), "")
            view.append({**block, "text": text, "pending": pending})
        return view


def _moved(picture: bytes, read: bytes | None) -> bool:
    if read is None or len(read) != len(picture):
        return True
    now = np.frombuffer(picture, dtype=np.uint8)[::COMPARE_EVERY].astype(np.int16)
    before = np.frombuffer(read, dtype=np.uint8)[::COMPARE_EVERY].astype(np.int16)
    return float(np.mean(np.abs(now - before) > STRONG_CHANGE)) > MOVED_SHARE
