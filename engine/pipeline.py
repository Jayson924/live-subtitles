"""Turns captured audio into translated subtitle events, running Whisper only while someone speaks."""

import collections
import gc
import glob
import os
import re
import site
import threading
import time

import numpy as np

import audio
from languages import same_language
from translators import KEY_REJECTED_MESSAGE, ClaudeTranslator, KeyRejected, TranslationError, UnusableAnswer

TICK_SECONDS = 0.5
END_OF_SPEECH_SECONDS = 0.5
MIN_SPEECH_SECONDS = 0.6
# Streamed words reach the overlay at most this often, so it repaints a dozen times a second at worst.
STREAM_INTERVAL_SECONDS = 0.08
MAX_UTTERANCE_SECONDS = 14
SILENCE_RMS = 1e-4
CONTEXT_LINES = 3
MAX_SENTENCES_PER_LINE = 2
# A line is cut by how long it took to say, which works in any language and without punctuation.
LINE_MIN_SECONDS = 2.0
LINE_TARGET_SECONDS = 4.0
LINE_HARD_SECONDS = 6.5
# A clear pause ends a line once it is long enough; an overdue line settles for a short breath.
PAUSE_SECONDS = 0.35
BREATH_SECONDS = 0.2
# Seconds of already-subtitled speech replayed to Whisper ahead of each new line.
LEAD_IN_SECONDS = 8
RECENT_LINES = 6
JOIN_SECONDS = 0.4
# On auto-detect a new language takes over at once when certain, or when likely twice in a row.
LANGUAGE_LIKELY = 0.6
LANGUAGE_CERTAIN = 0.9
# Speech scoring under this for the chosen language is someone else talking; set low so a real line is rarely lost.
OTHER_LANGUAGE_BELOW = 0.15
CLAUSE_END = re.compile(r"[,;:、，；：]$")
# A full stop inside "3.5" or "U.S.A" is not followed by a space, so it does not end a sentence.
SENTENCE_END = re.compile(r"[.!?…。！？]+[\"'”’)\]]*$")
SENTENCE = re.compile(r"\s*(.+?(?:[.!?…]+[\"'”’)\]]*(?=\s|$)|[。！？]+[」』”）]*|$))", re.S)
RESTART_KEYS ={"audio_source", "device", "whisper_model"}


def _sentences(text: str) -> list[tuple[int, int]]:
    """Returns the span of each sentence; a trailing unfinished one counts too."""
    return [match.span(1) for match in SENTENCE.finditer(text) if match.group(1)]


def _lines_of_sentences(text: str) -> list[str]:
    """Groups a transcript into subtitle lines short enough to read at a glance."""
    spans = _sentences(text)
    size = MAX_SENTENCES_PER_LINE
    # Slicing the original keeps its own spacing, which differs between scripts.
    return [text[group[0][0]:group[-1][1]] for group in (spans[i:i + size] for i in range(0, len(spans), size))]


def _longest_pause(samples: np.ndarray, after_seconds: float, at_least_seconds: float) -> float | None:
    """Returns the midpoint, in seconds, of the longest silence inside a stretch of speech."""
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    rate = audio.SAMPLE_RATE
    options = VadOptions(min_silence_duration_ms=int(at_least_seconds * 1000), speech_pad_ms=0)
    speech = get_speech_timestamps(samples, options)
    silences = [
        (following["start"] - previous["end"], (previous["end"] + following["start"]) / 2 / rate)
        for previous, following in zip(speech, speech[1:])
    ]
    late_enough = [silence for silence in silences if silence[1] >= after_seconds]
    return max(late_enough)[1] if late_enough else None


def _add_cuda_dll_dirs() -> None:
    # The pip nvidia wheels keep their DLLs outside the default search path.
    for folder in glob.glob(os.path.join(site.getsitepackages()[-1], "nvidia", "*", "bin")):
        os.add_dll_directory(folder)
        os.environ["PATH"] = folder + os.pathsep + os.environ["PATH"]


def _pick_device() -> str:
    _add_cuda_dll_dirs()
    import ctranslate2

    return "cuda" if ctranslate2.get_cuda_device_count() > 0 else "cpu"


class Engine:
    def __init__(self, settings: dict, publish, get_api_key):
        self.settings = settings
        self._publish = publish
        self._get_api_key = get_api_key
        self.status = {"state": "stopped", "message": "", "device": ""}
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._lock = threading.Lock()
        self._chunks: list[np.ndarray] = []
        self._last_audio = 0.0
        self._jobs = threading.Condition()
        self._final_jobs: collections.deque = collections.deque()
        self._partial_job = None
        self._whisper = None
        self._claude = None
        self._finished = 0
        self._shown = 0
        self._submitted = (0, "")
        self._translated = (0, "", "")
        self._earlier: collections.deque = collections.deque(maxlen=CONTEXT_LINES)
        self._recent: collections.deque = collections.deque(maxlen=RECENT_LINES)
        self._session_language = ""
        self._language_candidate = ("", 0)
        self._claude_key = None
        self._key_rejected = False
        self.problem = ""
        self._device = ""

    @property
    def running(self) -> bool:
        return self.status["state"] in ("loading", "listening")

    def start(self) -> None:
        if self.running:
            return
        self._stop = threading.Event()
        self._chunks = []
        self._final_jobs.clear()
        self._partial_job = None
        self._finished = 0
        self._shown = 0
        self._submitted = (0, "")
        self._translated = (0, "", "")
        self._earlier = collections.deque(maxlen=CONTEXT_LINES)
        self._recent = collections.deque(maxlen=RECENT_LINES)
        self._session_language = ""
        self._language_candidate = ("", 0)
        # Pressing Start is a fresh attempt, even with a key that was refused before.
        self._key_rejected = False
        self.problem = ""
        self._publish("notice", {"message": ""})
        self._set_status("loading", "Loading speech model (the first run downloads it)...")
        self._threads = [
            threading.Thread(target=self._run, args=(self._stop,), daemon=True),
            threading.Thread(target=self._translate_loop, args=(self._stop, True), daemon=True),
            threading.Thread(target=self._translate_loop, args=(self._stop, False), daemon=True),
        ]
        for thread in self._threads:
            thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._jobs:
            self._jobs.notify_all()
        for thread in self._threads:
            thread.join(timeout=5)
        self._threads = []
        # Dropping the model hands the VRAM back to the game.
        self._whisper = None
        gc.collect()
        if self.status["state"] != "error":
            self._set_status("stopped", "")
        self._publish("clear", {})

    def settings_changed(self, keys: set) -> None:
        if self.running and keys & RESTART_KEYS:
            self.stop()
            self.start()

    def _set_status(self, state: str, message: str) -> None:
        self.status = {"state": state, "message": message, "device": self._device}
        self._publish("status", self.status)

    def _notice(self, message: str) -> None:
        if self.problem != message:
            self.problem = message
            # The overlay hears it too: behind a game, untranslated text alone does not say why.
            self._publish("notice", {"message": message})
        if self.status["message"] != message:
            self._set_status(self.status["state"], message)

    def report_problem(self, message: str) -> None:
        if self.running:
            self._notice(message)

    def _run(self, stop: threading.Event) -> None:
        try:
            self._device = _pick_device()
            from faster_whisper import WhisperModel

            compute_type = "float16" if self._device == "cuda" else "int8"
            self._whisper = WhisperModel(
                self.settings["whisper_model"], device=self._device, compute_type=compute_type
            )
            capture = threading.Thread(target=self._capture, args=(stop,), daemon=True)
            capture.start()
            # A key problem found while the model loaded must survive the switch to listening.
            self._set_status("listening", self.problem)
            self._listen(stop)
        except Exception as error:
            if not stop.is_set():
                self._set_status("error", str(error))

    def _capture(self, stop: threading.Event) -> None:
        # A stopped capture can stay blocked on a silent device, so its late chunks are ignored.
        def on_chunk(chunk: np.ndarray) -> None:
            if not stop.is_set():
                self._on_chunk(chunk)

        try:
            audio.capture(self.settings["audio_source"], self.settings["device"], on_chunk, stop)
        except Exception as error:
            if not stop.is_set():
                self._set_status("error", f"Audio capture failed: {error}")
                stop.set()

    def _on_chunk(self, chunk: np.ndarray) -> None:
        with self._lock:
            self._chunks.append(chunk)
            self._last_audio = time.monotonic()

    def _snapshot(self) -> np.ndarray:
        with self._lock:
            if not self._chunks:
                return np.zeros(0, dtype=np.float32)
            buffer = np.concatenate(self._chunks)
            self._chunks = [buffer]
            return buffer

    def _drop(self, samples: int) -> None:
        with self._lock:
            buffer = np.concatenate(self._chunks) if self._chunks else np.zeros(0, dtype=np.float32)
            self._chunks = [buffer[samples:]]

    def _listen(self, stop: threading.Event) -> None:
        from faster_whisper.vad import VadOptions, get_speech_timestamps

        vad_options = VadOptions(min_silence_duration_ms=400, speech_pad_ms=200)
        rate = audio.SAMPLE_RATE
        utterance = 1
        heard = 0
        while not stop.wait(TICK_SECONDS):
            tick_started = time.monotonic()
            buffer = self._snapshot()
            grew = len(buffer) != heard
            heard = len(buffer)
            if len(buffer) < rate // 3:
                continue
            # Loopback delivers nothing while the PC is silent, so a stalled stream ends the sentence.
            stalled = time.monotonic() - self._last_audio > END_OF_SPEECH_SECONDS
            if float(np.sqrt(np.mean(buffer**2))) < SILENCE_RMS:
                self._drop(len(buffer))
                heard = 0
                continue
            speech = get_speech_timestamps(buffer, vad_options)
            if not speech:
                self._drop(max(0, len(buffer) - rate // 2))
                heard = min(heard, rate // 2)
                continue
            start, end = speech[0]["start"], speech[-1]["end"]
            ended = stalled or (len(buffer) - end) / rate >= END_OF_SPEECH_SECONDS
            too_long = len(buffer) >= MAX_UTTERANCE_SECONDS * rate
            if (end - start) < MIN_SPEECH_SECONDS * rate:
                # A blip this short is noise, and Whisper answers noise with invented words.
                if ended:
                    self._drop(end)
                    heard = 0
                continue
            if ended or too_long:
                # An over-long sentence is cut at its last pause so no word is split.
                cut = speech[-2]["end"] if too_long and not ended and len(speech) > 1 else end
                if self._other_language(buffer[start:cut]):
                    self._drop(cut)
                    heard = 0
                    continue
                text, spoken = self._transcribe(buffer[start:cut], final=True)
                self._drop(cut)
                heard = 0
                for line in _lines_of_sentences(text):
                    self._submit(utterance, True, line, spoken, tick_started)
                    utterance += 1
            elif grew:
                spoken_seconds = (len(buffer) - start) / rate
                if self._other_language(buffer[start:]):
                    # Long chatter is thrown away early so it cannot swallow the dialogue that follows.
                    if spoken_seconds >= LINE_TARGET_SECONDS:
                        self._drop(len(buffer))
                        heard = 0
                    continue
                if spoken_seconds >= LINE_TARGET_SECONDS:
                    line, samples, text, spoken = self._line_break(buffer[start:], spoken_seconds)
                elif self.settings["live_partials"]:
                    line = None
                    text, spoken = self._transcribe(buffer[start:], final=False)
                else:
                    continue
                if line:
                    self._drop(start + samples)
                    heard = 0
                    self._submit(utterance, True, line, spoken, tick_started)
                    utterance += 1
                elif text and self.settings["live_partials"]:
                    self._submit(utterance, False, text, spoken, tick_started)

    def _other_language(self, samples: np.ndarray) -> bool:
        chosen = self.settings["source_lang"]
        if not self.settings["only_spoken_language"] or chosen == "auto":
            return False
        _, _, probabilities = self._whisper.detect_language(samples)
        return dict(probabilities).get(chosen, 0.0) < OTHER_LANGUAGE_BELOW

    def _language(self, samples: np.ndarray) -> str:
        """Picks the language to recognize in; on auto-detect it holds steady through noise and short lines."""
        chosen = self.settings["source_lang"]
        if chosen != "auto":
            return chosen
        heard, probability, _ = self._whisper.detect_language(samples)
        if not self._session_language or heard == self._session_language:
            self._language_candidate = ("", 0)
            if probability >= LANGUAGE_LIKELY:
                self._session_language = heard
            return self._session_language or heard
        # A real change of language is detected firmly or repeatedly; noise is neither.
        repeats = self._language_candidate[1] + 1 if self._language_candidate[0] == heard else 1
        self._language_candidate = (heard, repeats)
        if probability >= LANGUAGE_CERTAIN or (probability >= LANGUAGE_LIKELY and repeats >= 2):
            self._session_language = heard
            self._language_candidate = ("", 0)
        return self._session_language

    def _line_break(self, samples: np.ndarray, spoken_seconds: float) -> tuple[str | None, int, str, str]:
        """Finds where a long stretch of speech can end a subtitle line: (line, its audio length, all text, language)."""
        language = self._language(samples)
        segments, info = self._whisper.transcribe(
            samples,
            language=language,
            beam_size=1,
            condition_on_previous_text=False,
            word_timestamps=True,
            # Without this Whisper retries a noisy stretch up to five times, stalling for seconds.
            temperature=0.0,
        )
        words = [word for segment in segments for word in segment.words or []]
        text = "".join(word.word for word in words).strip()
        # A line needs some length, and a following word to cut in front of.
        candidates = [i for i in range(len(words) - 1) if words[i].end >= LINE_MIN_SECONDS]
        sentence_ends = [i for i in candidates if SENTENCE_END.search(words[i].word.strip())]
        clause_ends = [i for i in candidates if CLAUSE_END.search(words[i].word.strip())]
        if sentence_ends:
            last = sentence_ends[0]
        elif clause_ends:
            last = clause_ends[-1]
        else:
            # No punctuation to go by, so the speaker's own pause is the most natural break.
            overdue = spoken_seconds >= LINE_HARD_SECONDS
            pause = _longest_pause(samples, LINE_MIN_SECONDS, BREATH_SECONDS if overdue else PAUSE_SECONDS)
            before_pause = [i for i in candidates if pause and (words[i].start + words[i].end) / 2 < pause]
            if before_pause:
                last = before_pause[-1]
            elif overdue and candidates:
                last = candidates[-1]
            else:
                return None, 0, text, language
        # Cutting midway to the next word keeps both words whole.
        cut = int((words[last].end + words[last + 1].start) / 2 * audio.SAMPLE_RATE)
        # Word timings drift, so the line's text comes from exactly the audio being cut off.
        line, language = self._transcribe(samples[:cut], final=True, language=language)
        return line or None, cut, text, language

    def _transcribe(self, samples: np.ndarray, final: bool, language: str = "") -> tuple[str, str]:
        language = language or self._language(samples)
        # A short line alone is easy to mishear, so it is recognized with the speech that led up to it.
        lead_in, already_said = self._lead_in(language)
        segments, _ = self._whisper.transcribe(
            np.concatenate([lead_in, samples]),
            language=language,
            beam_size=5 if final else 1,
            condition_on_previous_text=False,
            without_timestamps=True,
            # Handing over the earlier words means Whisper only has to write the new ones.
            prefix=already_said or None,
            temperature=0.0,
        )
        # Whisper invents text over noise; such segments score as low-confidence non-speech.
        kept = [s.text for s in segments if not (s.no_speech_prob > 0.6 and s.avg_logprob < -0.8)]
        text = "".join(kept).strip()
        if already_said and text.startswith(already_said):
            text = text[len(already_said):].strip()
        if final and text:
            self._recent.append((samples, text, language))
        return text, language

    def _lead_in(self, language: str) -> tuple[np.ndarray, str]:
        """Returns the last few finished lines in this language as one stretch of audio, with their words."""
        pause = np.zeros(int(JOIN_SECONDS * audio.SAMPLE_RATE), dtype=np.float32)
        pieces: list[np.ndarray] = []
        words: list[str] = []
        seconds = 0.0
        for samples, text, spoken in reversed(self._recent):
            seconds += len(samples) / audio.SAMPLE_RATE
            if spoken != language or seconds > LEAD_IN_SECONDS:
                break
            # A beat of silence keeps each line's words from running into the next.
            pieces[:0] = [samples, pause]
            words.insert(0, text)
        if not pieces:
            return np.zeros(0, dtype=np.float32), ""
        return np.concatenate(pieces), " ".join(words)

    def _submit(self, utterance: int, final: bool, text: str, spoken: str, heard_at: float) -> None:
        if not final:
            # Whisper often returns the same words between checks; asking Claude again buys nothing.
            if (utterance, text) == self._submitted:
                return
            self._submitted = (utterance, text)
        translating = not same_language(spoken, self.settings["target_lang"])
        if translating and self.settings["show_source"]:
            # The original words go up at once; the translation fills in when Claude answers.
            self._publish("subtitle", {
                "id": utterance, "final": final, "pending": True, "text": "", "source": text,
                "lang": spoken, "parts": None,
            })
        recognized_at = time.monotonic()
        with self._jobs:
            if final:
                self._finished = utterance
                self._final_jobs.append((utterance, True, text, spoken, heard_at, recognized_at))
                self._partial_job = None
            else:
                # Only the newest partial matters; older ones are overwritten unsent.
                self._partial_job = (utterance, False, text, spoken, heard_at, recognized_at)
            self._jobs.notify_all()

    def _next_job(self, stop: threading.Event, finals: bool):
        with self._jobs:
            while not stop.is_set():
                if finals and self._final_jobs:
                    return self._final_jobs.popleft()
                if not finals and self._partial_job:
                    job, self._partial_job = self._partial_job, None
                    return job
                self._jobs.wait(timeout=0.5)
        return None

    def _translate_loop(self, stop: threading.Event, finals: bool) -> None:
        """Finished sentences and in-progress updates each get a worker, so neither waits on the other."""
        earlier = self._earlier
        while (job := self._next_job(stop, finals)) is not None:
            utterance, final, text, spoken, heard_at, recognized_at = job

            def publish(translated: str, parts: dict | None) -> None:
                # An update for a sentence that has since finished would overwrite its final text.
                if not final and utterance <= self._finished:
                    return
                self._shown = utterance
                self._publish("subtitle", {
                    "id": utterance, "final": final, "text": translated, "source": text, "lang": spoken,
                    "parts": parts, "pending": False,
                    "ms": {
                        "speech": round((recognized_at - heard_at) * 1000),
                        "total": round((time.monotonic() - heard_at) * 1000),
                    },
                })

            context = list(earlier)
            # The subtitle keeps the quick plain wording; the matched answer arrives later as added detail.
            shown = {"text": "", "parts": None}

            last_streamed = 0.0

            def stream_words(written: str) -> None:
                nonlocal last_streamed
                now = time.monotonic()
                if shown["parts"] is None and now - last_streamed >= STREAM_INTERVAL_SECONDS:
                    last_streamed = now
                    publish(written, None)

            def publish_plain() -> None:
                # A line already showing a translation would shrink back to one word if it streamed again.
                on_text = stream_words if utterance != self._shown else None
                translated = self._translate(text, spoken, context, learning=False, on_text=on_text)
                shown["text"] = translated
                publish(translated, shown["parts"])
                self._translated = (utterance, text, translated)

            def publish_plain_quietly() -> None:
                # The matched request running alongside reports any failure.
                try:
                    publish_plain()
                except Exception:
                    pass

            try:
                learning = (
                    final
                    and self._learning_view()
                    and not same_language(spoken, self.settings["target_lang"])
                )
                if not learning:
                    publish_plain()
                else:
                    # The matched answer takes seconds, so a plain one is requested alongside unless it is showing.
                    if (utterance, text) != self._translated[:2]:
                        threading.Thread(target=publish_plain_quietly, daemon=True).start()
                    else:
                        shown["text"] = self._translated[2]
                    try:
                        parts = self._translate(text, spoken, context, learning=True)
                    except UnusableAnswer:
                        # The plain subtitle already stands; this line just goes without colors.
                        parts = None
                    if parts:
                        shown["parts"] = parts
                        matched_wording = "".join(chunk["text"] for chunk in parts["translation"]).strip()
                        publish(shown["text"] or matched_wording, parts)
                self._notice("")
            except KeyRejected as error:
                self._key_rejected = True
                self._notice(str(error))
                publish(shown["text"] or text, None)
            except TranslationError as error:
                self._notice(str(error))
                publish(shown["text"] or text, None)
            except Exception as error:
                self._notice(f"Translation failed: {error}")
                publish(shown["text"] or text, None)
            if final:
                earlier.append(text)

    def _learning_view(self) -> bool:
        settings = self.settings
        # Colors go to the transcript, romanization to the original line under the subtitle.
        return settings["color_words"] or (settings["show_source"] and settings["show_romanized"])

    def _translate(self, text: str, spoken: str, earlier: list[str], learning: bool, on_text=None):
        """Returns the translated text, or with learning the matched chunks of both sentences."""
        target = self.settings["target_lang"]
        if same_language(spoken, target):
            return text
        api_key = self._get_api_key()
        if self._claude is None or api_key != self._claude_key:
            self._claude = ClaudeTranslator(api_key)
            self._claude_key = api_key
            self._key_rejected = False
        if self._key_rejected:
            # Asking again with a refused key only repeats the refusal, once per sentence.
            raise KeyRejected(KEY_REJECTED_MESSAGE)
        if learning:
            # Only the finished, matched answer gets the extra thinking; live updates stay quick.
            return self._claude.translate_aligned(text, target, earlier, self.settings["effort"])
        return self._claude.translate(text, target, earlier, on_text)