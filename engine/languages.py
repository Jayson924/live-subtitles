"""Languages offered in the app, keyed by Whisper's language code."""

NAMES = {
    "en": "English",
    "zh": "Chinese (Simplified)",
    "zh-TW": "Chinese (Traditional)",
    "yue": "Cantonese",
    "ja": "Japanese",
    "ko": "Korean",
    "es": "Spanish",
    "pt": "Portuguese",
    "fr": "French",
    "de": "German",
    "it": "Italian",
    "nl": "Dutch",
    "ru": "Russian",
    "uk": "Ukrainian",
    "pl": "Polish",
    "tr": "Turkish",
    "ar": "Arabic",
    "hi": "Hindi",
    "id": "Indonesian",
    "ms": "Malay",
    "th": "Thai",
    "vi": "Vietnamese",
    "tl": "Tagalog",
    "sv": "Swedish",
}


def same_language(spoken: str, target: str) -> bool:
    # Whisper reports every Chinese script as "zh", so only an exact match is safe to skip.
    return spoken == target


def language_options() -> dict:
    return {
        "targets": [{"code": code, "name": name} for code, name in NAMES.items()],
        "sources": [{"code": code, "name": name} for code, name in NAMES.items() if "-" not in code],
    }
