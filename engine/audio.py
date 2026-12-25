"""Captures PC audio (WASAPI loopback), one app's audio or a microphone as 16 kHz mono float32."""

import ctypes
import threading
import warnings

import numpy as np
import soundcard as sc

import app_audio

SAMPLE_RATE = 16000
# The app listened to when "One app" is chosen and none has been picked.
DEFAULT_APP = "Discord.exe"
CHUNK_FRAMES = 1600

warnings.filterwarnings("ignore", category=sc.SoundcardRuntimeWarning)


def list_devices() -> dict:
    return {
        "system": [speaker.name for speaker in sc.all_speakers()],
        "mic": [mic.name for mic in sc.all_microphones(include_loopback=False)],
        "app": app_audio.list_apps(),
    }


def _open_device(source: str, name: str):
    if source == "system":
        speaker_name = name or sc.default_speaker().name
        return sc.get_microphone(speaker_name, include_loopback=True)
    return sc.get_microphone(name) if name else sc.default_microphone()


def capture(source: str, name: str, on_chunk, stop: threading.Event) -> None:
    """Blocks, feeding mono chunks to on_chunk until stop is set."""
    if source == "app":
        return app_audio.capture(name or DEFAULT_APP, on_chunk, stop)
    # soundcard only initializes COM on the thread that imported it.
    ctypes.windll.ole32.CoInitializeEx(None, 0)
    device = _open_device(source, name)
    channels = max(1, min(2, device.channels))
    with device.recorder(samplerate=SAMPLE_RATE, channels=channels) as recorder:
        while not stop.is_set():
            frames = recorder.record(numframes=CHUNK_FRAMES)
            on_chunk(np.ascontiguousarray(frames.mean(axis=1), dtype=np.float32))
