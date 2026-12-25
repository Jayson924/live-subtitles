"""Captures the sound of one app alone, through Windows' process loopback (Windows 10 2004 and later)."""

import ctypes
import os
import sys
import threading
from ctypes import POINTER, Structure, byref, c_void_p, wintypes

import numpy as np

# comtypes joins COM as it is imported; this makes it join the way soundcard already has, or it fails.
sys.coinit_flags = 0
from comtypes import COMMETHOD, GUID, HRESULT, COMObject, IUnknown

SAMPLE_RATE = 16000
PROCESS_LOOPBACK_DEVICE = "VAD\\Process_Loopback"
ACTIVATION_PROCESS_LOOPBACK = 1
INCLUDE_PROCESS_TREE = 0
VT_BLOB = 65
WAVE_FORMAT_IEEE_FLOAT = 3
SHARED_MODE = 0
# Loopback, event-driven, and converted by Windows to the format asked for.
STREAM_FLAGS = 0x00020000 | 0x00040000 | 0x80000000 | 0x08000000
BUFFER_100NS = 2_000_000
SILENT_BUFFER = 0x2
ACTIVATION_TIMEOUT_SECONDS = 5
WAIT_MILLISECONDS = 200


class IActivateAudioInterfaceAsyncOperation(IUnknown):
    _iid_ = GUID("{72A22D78-CDE4-431D-B8CC-843A71199B6D}")
    _methods_ = [
        COMMETHOD(
            [], HRESULT, "GetActivateResult",
            (["out"], POINTER(HRESULT), "result"),
            (["out"], POINTER(POINTER(IUnknown)), "activated"),
        ),
    ]


class IActivateAudioInterfaceCompletionHandler(IUnknown):
    _iid_ = GUID("{41D949AB-9862-444A-80F6-C261334DA5EB}")
    _methods_ = [
        COMMETHOD(
            [], HRESULT, "ActivateCompleted",
            (["in"], POINTER(IActivateAudioInterfaceAsyncOperation), "operation"),
        ),
    ]


class IAgileObject(IUnknown):
    _iid_ = GUID("{94EA2B94-E9CC-49E0-C0FF-EE64CA8F5B90}")
    _methods_ = []


class WAVEFORMATEX(Structure):
    _pack_ = 1
    _fields_ = [
        ("wFormatTag", wintypes.WORD),
        ("nChannels", wintypes.WORD),
        ("nSamplesPerSec", wintypes.DWORD),
        ("nAvgBytesPerSec", wintypes.DWORD),
        ("nBlockAlign", wintypes.WORD),
        ("wBitsPerSample", wintypes.WORD),
        ("cbSize", wintypes.WORD),
    ]


class IAudioClient(IUnknown):
    _iid_ = GUID("{1CB9AD4C-DBFA-4C32-B178-C2F568A703B2}")
    _methods_ = [
        COMMETHOD(
            [], HRESULT, "Initialize",
            (["in"], wintypes.DWORD, "share_mode"),
            (["in"], wintypes.DWORD, "flags"),
            (["in"], ctypes.c_longlong, "buffer_duration"),
            (["in"], ctypes.c_longlong, "periodicity"),
            (["in"], POINTER(WAVEFORMATEX), "format"),
            (["in"], c_void_p, "session"),
        ),
        COMMETHOD([], HRESULT, "GetBufferSize", (["out"], POINTER(wintypes.UINT), "frames")),
        COMMETHOD([], HRESULT, "GetStreamLatency", (["out"], POINTER(ctypes.c_longlong), "latency")),
        COMMETHOD([], HRESULT, "GetCurrentPadding", (["out"], POINTER(wintypes.UINT), "frames")),
        COMMETHOD(
            [], HRESULT, "IsFormatSupported",
            (["in"], wintypes.DWORD, "share_mode"),
            (["in"], POINTER(WAVEFORMATEX), "format"),
            (["out"], POINTER(c_void_p), "closest"),
        ),
        COMMETHOD([], HRESULT, "GetMixFormat", (["out"], POINTER(c_void_p), "format")),
        COMMETHOD(
            [], HRESULT, "GetDevicePeriod",
            (["out"], POINTER(ctypes.c_longlong), "default_period"),
            (["out"], POINTER(ctypes.c_longlong), "minimum_period"),
        ),
        COMMETHOD([], HRESULT, "Start"),
        COMMETHOD([], HRESULT, "Stop"),
        COMMETHOD([], HRESULT, "Reset"),
        COMMETHOD([], HRESULT, "SetEventHandle", (["in"], wintypes.HANDLE, "event")),
        COMMETHOD(
            [], HRESULT, "GetService",
            (["in"], POINTER(GUID), "interface"),
            (["out"], POINTER(POINTER(IUnknown)), "service"),
        ),
    ]


class IAudioCaptureClient(IUnknown):
    _iid_ = GUID("{C8ADBD64-E71E-48A0-A4DE-185C395CD317}")
    _methods_ = [
        COMMETHOD(
            [], HRESULT, "GetBuffer",
            (["out"], POINTER(c_void_p), "data"),
            (["out"], POINTER(wintypes.UINT), "frames"),
            (["out"], POINTER(wintypes.DWORD), "flags"),
            (["out"], POINTER(ctypes.c_ulonglong), "device_position"),
            (["out"], POINTER(ctypes.c_ulonglong), "counter_position"),
        ),
        COMMETHOD([], HRESULT, "ReleaseBuffer", (["in"], wintypes.UINT, "frames")),
        COMMETHOD([], HRESULT, "GetNextPacketSize", (["out"], POINTER(wintypes.UINT), "frames")),
    ]


class _LoopbackParams(Structure):
    _fields_ = [
        ("activation_type", wintypes.DWORD),
        ("process_id", wintypes.DWORD),
        ("loopback_mode", wintypes.DWORD),
    ]


class _BlobVariant(Structure):
    _fields_ = [
        ("vt", wintypes.USHORT),
        ("reserved", wintypes.USHORT * 3),
        ("size", wintypes.ULONG),
        ("data", c_void_p),
    ]


class _ActivationDone(COMObject):
    # Windows calls back on its own thread, which only an agile object may receive.
    _com_interfaces_ = [IActivateAudioInterfaceCompletionHandler, IAgileObject]

    def __init__(self):
        super().__init__()
        self.done = threading.Event()

    def ActivateCompleted(self, operation):
        self.done.set()
        return 0


class _ProcessEntry(Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


kernel32 = ctypes.windll.kernel32
kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, POINTER(_ProcessEntry)]
kernel32.Process32NextW.argtypes = [wintypes.HANDLE, POINTER(_ProcessEntry)]
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CreateEventW.restype = wintypes.HANDLE
kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
user32 = ctypes.windll.user32
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, POINTER(wintypes.DWORD)]


def _processes() -> list[tuple[int, int, str]]:
    """Returns (id, parent id, program file name) for every running process."""
    snapshot = kernel32.CreateToolhelp32Snapshot(0x2, 0)
    entry = _ProcessEntry()
    entry.dwSize = ctypes.sizeof(_ProcessEntry)
    found = []
    more = kernel32.Process32FirstW(snapshot, byref(entry))
    while more:
        found.append((entry.th32ProcessID, entry.th32ParentProcessID, entry.szExeFile))
        more = kernel32.Process32NextW(snapshot, byref(entry))
    kernel32.CloseHandle(snapshot)
    return found


def list_apps() -> list[str]:
    """Names the programs that have a window open, which is where an app to listen to is found."""
    with_window: set[int] = set()

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def note(window, _):
        if user32.IsWindowVisible(window) and user32.GetWindowTextLengthW(window):
            process = wintypes.DWORD()
            user32.GetWindowThreadProcessId(window, byref(process))
            with_window.add(process.value)
        return True

    user32.EnumWindows(note, 0)
    own = os.getpid()
    names = {name for process, _, name in _processes() if process in with_window and process != own}
    return sorted(names, key=str.lower)


def _main_process(app: str) -> int:
    """Finds the app's first process; its helpers, which often make the sound, descend from it."""
    running = [(process, parent) for process, parent, name in _processes() if name.lower() == app.lower()]
    own = {process for process, _ in running}
    roots = [process for process, parent in running if parent not in own]
    if not roots:
        raise RuntimeError(f"{app.removesuffix('.exe')} is not running.")
    return roots[0]


def capture(app: str, on_chunk, stop: threading.Event) -> None:
    """Blocks, feeding the app's sound as 16 kHz mono chunks to on_chunk until stop is set."""
    capture_process(_main_process(app), on_chunk, stop)


def capture_process(process: int, on_chunk, stop: threading.Event) -> None:
    ctypes.windll.ole32.CoInitializeEx(None, 0)
    client = _activate(process)
    sample_format = WAVEFORMATEX(WAVE_FORMAT_IEEE_FLOAT, 1, SAMPLE_RATE, SAMPLE_RATE * 4, 4, 32, 0)
    client.Initialize(SHARED_MODE, STREAM_FLAGS, BUFFER_100NS, 0, byref(sample_format), None)
    ready = kernel32.CreateEventW(None, False, False, None)
    client.SetEventHandle(ready)
    reader = client.GetService(byref(IAudioCaptureClient._iid_)).QueryInterface(IAudioCaptureClient)
    client.Start()
    try:
        while not stop.is_set():
            kernel32.WaitForSingleObject(ready, WAIT_MILLISECONDS)
            while reader.GetNextPacketSize():
                data, frames, flags, _, _ = reader.GetBuffer()
                if frames and not flags & SILENT_BUFFER:
                    samples = np.ctypeslib.as_array(ctypes.cast(data, POINTER(ctypes.c_float)), (frames,))
                    on_chunk(samples.copy())
                reader.ReleaseBuffer(frames)
    finally:
        client.Stop()
        kernel32.CloseHandle(ready)


def _activate(process: int):
    params = _LoopbackParams(ACTIVATION_PROCESS_LOOPBACK, process, INCLUDE_PROCESS_TREE)
    variant = _BlobVariant(VT_BLOB, (0, 0, 0), ctypes.sizeof(params), ctypes.addressof(params))
    handler = _ActivationDone()
    operation = POINTER(IActivateAudioInterfaceAsyncOperation)()
    activate = ctypes.windll.mmdevapi.ActivateAudioInterfaceAsync
    activate.restype = HRESULT
    activate.argtypes = [
        wintypes.LPCWSTR, POINTER(GUID), POINTER(_BlobVariant),
        POINTER(IActivateAudioInterfaceCompletionHandler),
        POINTER(POINTER(IActivateAudioInterfaceAsyncOperation)),
    ]
    activate(
        PROCESS_LOOPBACK_DEVICE, byref(IAudioClient._iid_), byref(variant),
        handler.QueryInterface(IActivateAudioInterfaceCompletionHandler), byref(operation),
    )
    if not handler.done.wait(ACTIVATION_TIMEOUT_SECONDS):
        raise RuntimeError("Windows did not open the app's audio.")
    result, activated = operation.GetActivateResult()
    if result < 0:
        raise OSError(f"Windows refused the app's audio (error {result & 0xFFFFFFFF:#010x}).")
    return activated.QueryInterface(IAudioClient)
