"""Translates recognized speech with Claude, optionally with phrase matching and romanization."""

import json

import anthropic

from languages import NAMES

MODEL = "claude-opus-5-5"
# Screen text and transcript color matching are not read live; this model has no fast mode and rejects `speed`.
BACKGROUND_MODEL = "claude-sonnet-5-6"
EFFORTS = ["low", "medium", "high"]
FALLBACK_BETA = "server-side-fallback-2026-07-01"
NO_KEY_MESSAGE = "No Claude API key saved, so subtitles show the original words untranslated."
KEY_REJECTED_MESSAGE = "Claude rejected the API key. It may be mistyped, expired or revoked."
NO_ACCESS_MESSAGE = "This Claude account cannot use the Claude model this app translates with."
NO_CREDIT_MESSAGE = "The Claude account is out of API credit."
UNREACHABLE_MESSAGE = "Cannot reach Claude. Check the internet connection."

# Casual speech and chat are where a cautious translation goes wrong, so every prompt carries this.
REGISTER_RULE = (
    " People here talk casually. Translate slang, chat abbreviations, laughter marks, mixed-in "
    "foreign words and regional idioms by what they mean, using the natural {target} equivalent "
    "in the same tone; never leave such a word in the original language or render an idiom "
    "word for word. Translate profanity, insults and crude jokes at exactly the strength of the "
    "original, with the {target} words a native speaker would use: do not soften, censor or "
    "drop them, and do not add swearing or emphasis the original lacks, since the reader needs "
    "to know exactly what was said."
)

SYSTEM_PROMPT = (
    "You translate live speech into {target} for on-screen subtitles. The text comes from "
    "automatic speech recognition, so it can contain mishearings or stop mid-sentence. "
    "Reply with only the {target} translation of the text inside <line>: natural, concise, "
    "no notes or quotation marks. Write it once and stop: never comment on it, reconsider it "
    "or offer a second version, because every character you write appears on screen. Lines "
    "inside <earlier> are context only; do not translate them. If the line is already in "
    "{target}, return it unchanged."
) + REGISTER_RULE

# Chunks travel as "text^group^roman|text^group" strings: far fewer tokens than a JSON object each.
ALIGNED_PROMPT = (
    "You translate live speech into {target} for on-screen subtitles that also teach the spoken "
    "language. The text comes from automatic speech recognition, so it can contain mishearings "
    "or stop mid-sentence. Translate only the text inside <line>; lines inside <earlier> are "
    "context." + REGISTER_RULE + "\n\n"
    "Return JSON with two strings. `translation` is the {target} subtitle and `source` is the "
    "original line, each split into chunks separated by `|`. A chunk is written `text^group`. "
    "Chunks that express the same meaning share a group number, counting from 1 in the order "
    "the translation reads; use 0 for punctuation and for words with no counterpart. Keep words "
    "that belong together in one chunk, such as a verb with its subject pronoun. Removing the "
    "markers and joining the chunk texts must reproduce each sentence exactly, so keep every "
    "space at the start of the chunk that follows it.\n\n"
    "A source chunk in a non-Latin script adds its romanization as a third field, "
    "`text^group^romanization`, in that language's standard system (pinyin with tone marks, "
    "Hepburn, Revised Romanization). Leave the third field out for Latin script.\n\n"
    "Example for Japanese into English:\n"
    '{{"translation": "I^1|\'m going^4| to Tokyo^3| tomorrow^2|.^0", '
    '"source": "私は^1^watashi wa|明日^2^ashita|東京に^3^Tōkyō ni|行きます^4^ikimasu|。^0"}}'
)
ALIGNED_SCHEMA = {
    "type": "object",
    "properties": {"translation": {"type": "string"}, "source": {"type": "string"}},
    "required": ["translation", "source"],
    "additionalProperties": False,
}

SCREEN_PROMPT = (
    "You translate text read off a computer screen into {target}. The user message is a JSON "
    "array of text blocks produced by OCR from a web page or chat window, top to bottom, so "
    "a block can mix a sender's name or a time with their message. The OCR confuses "
    "characters that look alike: l, I, 1 and |; O and 0; S and 5; B and 8; rn and m. Before "
    "translating, work out what was really written: a token that is no word in the language, "
    "such as `fll`, `FS` or `l0`, is most likely a key name, number or code with such a swap "
    "(F11, F5, 10). Translate the corrected text and keep every such token; never drop one or "
    "replace it with a pronoun or filler. Return JSON with `translations`: one string per block, in the same order. Write "
    "a natural {target} translation of the message or text itself, leaving out the sender's "
    "name, badges and times, since it is shown right beside the original. Use an empty "
    "string for a block that is already in {target} or carries no message to translate: a "
    "block that is only a name, only a time or date, only numbers, or OCR noise, even if you "
    "could render it in {target}. Other blocks are context for each "
    "one; never merge or split blocks."
) + REGISTER_RULE
SCREEN_SCHEMA = {
    "type": "object",
    "properties": {"translations": {"type": "array", "items": {"type": "string"}}},
    "required": ["translations"],
    "additionalProperties": False,
}


class TranslationError(Exception):
    pass


class UnusableAnswer(TranslationError):
    """Claude answered, but not in a shape that can be shown; asking again may work."""


class KeyRejected(TranslationError):
    """Claude refused the key itself, so retrying with it cannot work."""


def check_key(api_key: str | None) -> str:
    """Returns what is wrong with the key, or an empty string when Claude accepts it."""
    try:
        # Looking up the model is free and fails the same way a translation would.
        anthropic.Anthropic(api_key=api_key or None, timeout=10.0, max_retries=0).models.retrieve(MODEL)
    except anthropic.AuthenticationError:
        return KEY_REJECTED_MESSAGE
    except (anthropic.PermissionDeniedError, anthropic.NotFoundError):
        return NO_ACCESS_MESSAGE
    except anthropic.APIConnectionError:
        return UNREACHABLE_MESSAGE
    except anthropic.AnthropicError as error:
        return f"Claude is not set up: {error}"
    except TypeError as error:
        if "authentication" not in str(error):
            raise
        return NO_KEY_MESSAGE
    return ""


def _parse_chunks(packed: str) -> list[dict]:
    chunks = []
    for piece in packed.split("|"):
        text, _, rest = piece.partition("^")
        group, _, roman = rest.partition("^")
        if text:
            chunks.append({
                "text": text,
                "group": int(group) if group.strip().isdigit() else 0,
                "roman": roman.strip(),
            })
    return chunks


class ClaudeTranslator:
    def __init__(self, api_key: str | None):
        # Without a saved key the SDK falls back to ANTHROPIC_API_KEY or an `ant auth login` profile.
        try:
            self._client = anthropic.Anthropic(api_key=api_key or None, timeout=20.0, max_retries=1)
        except anthropic.AnthropicError as error:
            raise TranslationError(f"Claude is not set up: {error}") from error

    def translate(self, text: str, target: str, earlier: list[str], on_text=None) -> str:
        """Returns the translation; on_text, if given, receives the text so far as Claude writes it."""
        system = SYSTEM_PROMPT.format(target=NAMES[target])
        answer = self._ask(text, earlier, system, on_text=on_text)
        # A subtitle is one paragraph; anything before a blank line is the model thinking aloud.
        return answer.split("\n\n")[-1].strip() or text

    def translate_aligned(self, text: str, target: str, earlier: list[str], effort: str) -> dict:
        """Returns {"translation": [...], "source": [...]} chunks with matching group numbers."""
        system = ALIGNED_PROMPT.format(target=NAMES[target])
        answer = self._ask(text, earlier, system, effort, ALIGNED_SCHEMA, model=BACKGROUND_MODEL, fast=False)
        try:
            packed = json.loads(answer)
            parts = {
                "translation": _parse_chunks(packed["translation"]),
                "source": _parse_chunks(packed["source"]),
            }
        except (ValueError, KeyError, TypeError) as error:
            raise UnusableAnswer("Claude returned an unreadable answer.") from error
        covered = sum(len(chunk["text"]) for chunk in parts["source"])
        # A broken chunk list loses most of the sentence, which shows as the original not being covered.
        if not parts["translation"] or covered < 0.6 * len(text.strip()):
            raise UnusableAnswer("Claude returned an incomplete translation.")
        return parts

    def translate_blocks(self, blocks: list[str], target: str) -> list[str]:
        """Translates text read off the screen; an empty string marks a block that needs no translation."""
        system = SCREEN_PROMPT.format(target=NAMES[target])
        blocks_json = json.dumps(blocks, ensure_ascii=False)
        answer = self._ask_content(blocks_json, system, schema=SCREEN_SCHEMA, model=BACKGROUND_MODEL, fast=False)
        try:
            translations = json.loads(answer)["translations"]
        except (ValueError, KeyError, TypeError) as error:
            raise TranslationError("Claude returned an unreadable answer.") from error
        if len(translations) != len(blocks):
            raise TranslationError("Claude returned an unreadable answer.")
        return [str(translation).strip() for translation in translations]

    def _ask(self, text, earlier, system, effort="low", schema=None, on_text=None, model=MODEL, fast=True) -> str:
        context = "".join(f"{line}\n" for line in earlier)
        content = f"<earlier>\n{context}</earlier>\n<line>{text}</line>"
        return self._ask_content(content, system, effort, schema, on_text, model, fast)

    def _ask_content(
        self, content, system, effort="low", schema=None, on_text=None, model=MODEL, fast=True
    ) -> str:
        output_config: dict = {"effort": effort}
        if schema:
            output_config["format"] = {"type": "json_schema", "schema": schema}
        request = dict(
            model=model,
            max_tokens=4000,
            system=system,
            output_config=output_config,
            messages=[{"role": "user", "content": content}],
        )
        if fast:
            # Subtitles are read live, so every subtitle request pays for fast mode.
            request["speed"] = "fast"
        open_stream = self._client.beta.messages.stream(betas=[FALLBACK_BETA], fallbacks="default", **request)
        written = ""
        try:
            with open_stream as stream:
                for delta in stream.text_stream:
                    written += delta
                    if on_text:
                        on_text(written)
                response = stream.get_final_message()
        except anthropic.AuthenticationError as error:
            raise KeyRejected(KEY_REJECTED_MESSAGE) from error
        except anthropic.PermissionDeniedError as error:
            raise TranslationError(NO_ACCESS_MESSAGE) from error
        except anthropic.RateLimitError as error:
            if fast:
                # Fast mode has its own rate limit; the standard speed may still have room.
                return self._ask_content(content, system, effort, schema, on_text, model, fast=False)
            raise TranslationError("Claude rate limit reached.") from error
        except anthropic.APIStatusError as error:
            if "credit balance" in str(error.message).lower():
                raise TranslationError(NO_CREDIT_MESSAGE) from error
            raise TranslationError(f"Claude error {error.status_code}: {error.message}") from error
        except anthropic.APIConnectionError as error:
            raise TranslationError(UNREACHABLE_MESSAGE) from error
        except anthropic.AnthropicError as error:
            raise TranslationError(f"Claude is not set up: {error}") from error
        except TypeError as error:
            # The SDK raises this at request time when it finds no credentials at all.
            if "authentication" not in str(error):
                raise
            raise TranslationError(NO_KEY_MESSAGE) from error

        if response.stop_reason == "refusal":
            raise TranslationError("Claude declined to translate that line.")
        return written.strip()
