"""Local HTTP API and event stream the desktop shell talks to, on 127.0.0.1 only."""

import argparse
import ctypes
import json
import os
import queue
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import keyring

import audio
from languages import NAMES, language_options
from pipeline import Engine
from screen import ScreenReader
from screen import languages as screen_languages
from translators import EFFORTS, KEY_REJECTED_MESSAGE, check_key

ALLOWED_ORIGINS = {
    "http://tauri.localhost",
    "https://tauri.localhost",
    "tauri://localhost",
    "http://127.0.0.1:1430",
}
KEYRING_SERVICE = "LiveSubtitles"
KEYRING_USER = "anthropic-api-key"
SETTINGS_PATH = os.path.join(os.environ["APPDATA"], "LiveSubtitles", "settings.json")
WHISPER_MODELS = ["large-v3-turbo", "large-v3", "medium", "small"]
# The overlay draws subtitles only, so status chatter never wakes it.
VIEW_TOPICS = {
    "overlay": {"subtitle", "clear", "settings", "notice"},
    "main": {"subtitle", "clear", "settings", "status", "screen_status"},
    "screen": {"screen", "screen_status", "settings"},
    "area": {"screen", "screen_moving", "screen_status", "settings"},
}

DEFAULT_SETTINGS = {
    "audio_source": "system",
    "device": "",
    "source_lang": "auto",
    "only_spoken_language": False,
    "screen_lang": "",
    "screen_display": "beside",
    "screen_text_scale": 1.0,
    "target_lang": "en",
    "whisper_model": WHISPER_MODELS[0],
    "live_partials": True,
    "show_source": True,
    "show_romanized": True,
    "color_words": True,
    "font_size": 30,
    "background_opacity": 0.55,
    "linger_seconds": 6,
    "max_lines": 3,
    "effort": "medium",
}
ALLOWED_VALUES = {
    "audio_source": {"system", "mic", "app"},
    "screen_display": {"beside", "panel"},
    "effort": set(EFFORTS),
    "whisper_model": set(WHISPER_MODELS),
    "target_lang": set(NAMES),
    "source_lang": {"auto", *NAMES},
}


def load_settings() -> dict:
    settings = dict(DEFAULT_SETTINGS)
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as file:
            settings.update(valid_changes(json.load(file)))
    except (OSError, ValueError):
        pass
    return settings


def save_settings(settings: dict) -> None:
    os.makedirs(os.path.dirname(SETTINGS_PATH), exist_ok=True)
    with open(SETTINGS_PATH, "w", encoding="utf-8") as file:
        json.dump(settings, file, indent=2)


def valid_changes(changes: dict) -> dict:
    valid = {}
    for key, value in changes.items():
        default = DEFAULT_SETTINGS.get(key)
        if default is None:
            continue
        if isinstance(default, (int, float)) and not isinstance(default, bool):
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                valid[key] = value
        elif type(value) is type(default) and value in ALLOWED_VALUES.get(key, {value}):
            valid[key] = value
    return valid


class EventHub:
    def __init__(self):
        self._lock = threading.Lock()
        self._subscribers: list[tuple[set, queue.Queue]] = []

    def subscribe(self, view: str) -> queue.Queue:
        events: queue.Queue = queue.Queue(maxsize=200)
        with self._lock:
            self._subscribers.append((VIEW_TOPICS.get(view, VIEW_TOPICS["main"]), events))
        return events

    def unsubscribe(self, events: queue.Queue) -> None:
        with self._lock:
            self._subscribers = [entry for entry in self._subscribers if entry[1] is not events]

    def publish(self, topic: str, data: dict) -> None:
        with self._lock:
            subscribers = list(self._subscribers)
        for topics, events in subscribers:
            if topic in topics:
                try:
                    events.put_nowait((topic, data))
                except queue.Full:
                    pass


class App:
    def __init__(self, locked_target: str = ""):
        self.hub = EventHub()
        self.settings = load_settings()
        self.locked_target = locked_target if locked_target in NAMES else ""
        # The full app shares this settings file, so its own language choice is kept on disk.
        self._saved_target = self.settings["target_lang"]
        if self.locked_target:
            self.settings["target_lang"] = self.locked_target
        self._api_key = keyring.get_password(KEYRING_SERVICE, KEYRING_USER)
        self.engine = Engine(self.settings, self.hub.publish, lambda: self._api_key)
        self.screen = ScreenReader(self.settings, self.hub.publish, lambda: self._api_key)
        self.control = threading.Lock()
        self.key_problem = ""

    def state(self) -> dict:
        return {
            "settings": self.settings,
            "status": self.engine.status,
            "devices": audio.list_devices(),
            "languages": language_options(),
            "efforts": EFFORTS,
            "whisper_models": WHISPER_MODELS,
            "has_api_key": bool(self._api_key),
            "key_problem": self.key_problem,
            "locked_target": self.locked_target,
            "screen": self.screen.status,
            "screen_languages": screen_languages(),
        }

    def start(self) -> None:
        self.engine.start()
        # Checked alongside model loading, so a dead key is known before anyone speaks.
        threading.Thread(target=self._check_key_for_listening, daemon=True).start()

    def _check_key_for_listening(self) -> None:
        self.key_problem = check_key(self._api_key)
        if self.key_problem:
            self.engine.report_problem(self.key_problem)

    def update_settings(self, changes: dict) -> None:
        changes = {k: v for k, v in valid_changes(changes).items() if self.settings[k] != v}
        if self.locked_target:
            changes.pop("target_lang", None)
        if not changes:
            return
        if "audio_source" in changes and "device" not in changes:
            changes["device"] = ""
        self.settings.update(changes)
        if self.locked_target:
            save_settings({**self.settings, "target_lang": self._saved_target})
        else:
            save_settings(self.settings)
        self.hub.publish("settings", self.settings)
        self.engine.settings_changed(set(changes))
        self.screen.settings_changed(set(changes))

    def set_screen_area(self, body: dict) -> None:
        try:
            self.screen.set_area(*(int(body[side]) for side in ("left", "top", "width", "height")))
        except (KeyError, TypeError, ValueError):
            pass

    def set_api_key(self, key: str) -> None:
        if key:
            self.key_problem = check_key(key)
            # A refused key is not kept; a key that merely could not be checked is.
            if self.key_problem == KEY_REJECTED_MESSAGE:
                return
            keyring.set_password(KEYRING_SERVICE, KEYRING_USER, key)
        else:
            self.key_problem = ""
            if self._api_key:
                keyring.delete_password(KEYRING_SERVICE, KEYRING_USER)
        self._api_key = key or None


class Handler(BaseHTTPRequestHandler):
    app: App
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:
        pass

    def _origin_allowed(self) -> bool:
        origin = self.headers.get("Origin")
        return origin is None or origin in ALLOWED_ORIGINS

    def _cors(self) -> None:
        origin = self.headers.get("Origin")
        if origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Vary", "Origin")

    def _json(self, status: int, body: dict) -> None:
        payload = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self._cors()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_OPTIONS(self) -> None:
        self.send_response(204 if self._origin_allowed() else 403)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        if not self._origin_allowed():
            return self._json(403, {"error": "origin not allowed"})
        url = urlparse(self.path)
        if url.path == "/state":
            return self._json(200, self.app.state())
        if url.path == "/events":
            return self._stream(parse_qs(url.query).get("view", ["main"])[0])
        self._json(404, {"error": "not found"})

    def do_POST(self) -> None:
        if not self._origin_allowed():
            return self._json(403, {"error": "origin not allowed"})
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self._json(400, {"error": "invalid JSON"})
        app = self.app
        with app.control:
            if self.path == "/start":
                app.start()
            elif self.path == "/stop":
                app.engine.stop()
            elif self.path == "/screen/start":
                app.screen.start()
            elif self.path == "/screen/stop":
                app.screen.stop()
            elif self.path == "/screen/pause":
                app.screen.paused = body.get("paused") is True
            elif self.path == "/screen/area":
                app.set_screen_area(body)
            elif self.path == "/settings":
                app.update_settings(body)
            elif self.path == "/api-key":
                app.set_api_key(str(body.get("key", "")).strip())
            else:
                return self._json(404, {"error": "not found"})
        self._json(200, app.state())

    def _stream(self, view: str) -> None:
        self.send_response(200)
        self._cors()
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        events = self.app.hub.subscribe(view)
        try:
            # A window opened mid-session needs the current state, not just the next change.
            self._send_event("settings", self.app.settings)
            if view == "overlay" and self.app.engine.running:
                self._send_event("notice", {"message": self.app.engine.problem})
            if view == "main":
                self._send_event("status", self.app.engine.status)
            if view in ("screen", "area"):
                self._send_event("screen", {"blocks": self.app.screen.blocks})
            if view != "overlay":
                self._send_event("screen_status", self.app.screen.status)
            while True:
                try:
                    self._send_event(*events.get(timeout=20))
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
        except OSError:
            pass
        finally:
            self.app.hub.unsubscribe(events)

    def _send_event(self, topic: str, data: dict) -> None:
        self.wfile.write(f"event: {topic}\ndata: {json.dumps(data)}\n\n".encode("utf-8"))
        self.wfile.flush()


kernel32 = ctypes.windll.kernel32
# Handles are pointer-sized; ctypes would otherwise truncate them to 32 bits.
kernel32.OpenProcess.restype = ctypes.c_void_p
kernel32.GetCurrentProcess.restype = ctypes.c_void_p
kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
kernel32.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]


def exit_with_parent(pid: int) -> None:
    synchronize = 0x00100000
    handle = kernel32.OpenProcess(synchronize, False, pid)
    if handle:
        kernel32.WaitForSingleObject(handle, 0xFFFFFFFF)
    os._exit(0)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=48731)
    parser.add_argument("--parent-pid", type=int, default=0)
    parser.add_argument("--lock-target", default="")
    args = parser.parse_args()

    # Below-normal priority keeps games and calls ahead of the speech model on the CPU.
    below_normal = 0x00004000
    kernel32.SetPriorityClass(kernel32.GetCurrentProcess(), below_normal)
    if args.parent_pid:
        threading.Thread(target=exit_with_parent, args=(args.parent_pid,), daemon=True).start()

    Handler.app = App(args.lock_target)
    # On Windows address reuse would let a second engine bind the same port and split the requests.
    ThreadingHTTPServer.allow_reuse_address = False
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    server.daemon_threads = True
    server.serve_forever()


if __name__ == "__main__":
    main()
