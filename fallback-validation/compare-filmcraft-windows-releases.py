"""Compare the published FilmCraft Windows releases on one native runner."""

import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import secrets
import socket
import statistics
import subprocess
import tempfile
import time
import urllib.request
import zipfile


VERSIONS = ("0.20.1", "0.21.0")
USER32 = ctypes.WinDLL("user32")
WINDOW_CALLBACK = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
USER32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, wintypes.UINT]
USER32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
USER32.IsWindowVisible.argtypes = [wintypes.HWND]
USER32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]


def unpack(version, root):
    name = f"filmcraft-{version}-windows-x64-portable.zip"
    target = root / name
    urllib.request.urlretrieve(f"https://github.com/storytold/filmcraft/releases/download/v{version}/{name}", target)
    with zipfile.ZipFile(target) as release:
        release.extractall(root / version)
    return next((root / version).rglob("filmcraft.exe"))


def size_window(pid):
    windows = []

    @WINDOW_CALLBACK
    def collect(hwnd, _):
        owner = wintypes.DWORD()
        USER32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and USER32.IsWindowVisible(hwnd):
            rect = wintypes.RECT()
            USER32.GetClientRect(hwnd, ctypes.byref(rect))
            windows.append((rect.right * rect.bottom, hwnd))
        return True

    USER32.EnumWindows(collect, 0)
    if not windows:
        raise RuntimeError("no visible FilmCraft window")
    _, hwnd = max(windows)
    if not USER32.SetWindowPos(hwnd, None, 6, 6, 980, 700, 0x14):
        raise RuntimeError("could not size the FilmCraft window")
    rect = wintypes.RECT()
    USER32.GetClientRect(hwnd, ctypes.byref(rect))
    return [rect.right, rect.bottom]


def request(stream, token, method, params=None):
    stream.write((json.dumps({"id": 1, "token": token, "method": method, "params": params or {}}) + "\n").encode())
    stream.flush()
    reply = json.loads(stream.readline())
    if reply.get("ok") is False or reply.get("error"):
        raise RuntimeError(f"{method} failed: {reply.get('error')}")
    return reply.get("result", reply)


def run(exe, directory, port, *, backend="dx12", graphics=None, move_count=50, startup_timeout=60):
    directory.mkdir()
    token = secrets.token_hex(32)
    env = {**os.environ, "FILMCRAFT_CONTROL_TOKEN": token, "RUST_LOG": "info"}
    if backend is None:
        env.pop("WGPU_BACKEND", None)
    else:
        env["WGPU_BACKEND"] = backend
    command = [str(exe), "--empty", "--no-recover", "--data-dir", str(directory),
               "--control", str(port), "--control-input-only"]
    if graphics is not None:
        command.extend(("--graphics", graphics))
    with (directory / "console.log").open("wb") as log:
        started = time.monotonic()
        app = subprocess.Popen(command, cwd=exe.parent, env=env, stdout=log, stderr=log)
        try:
            deadline = started + startup_timeout
            while time.monotonic() < deadline:
                if app.poll() is not None:
                    raise RuntimeError(f"FilmCraft quit at startup: {app.returncode}")
                try:
                    conn = socket.create_connection(("127.0.0.1", port), timeout=2)
                    break
                except OSError:
                    time.sleep(0.25)
            else:
                raise RuntimeError("the FilmCraft control server did not start")
            conn.settimeout(20)
            with conn, conn.makefile("rwb") as stream:
                request(stream, token, "ui.inspect")
                first_response_ms = (time.monotonic() - started) * 1000
                window = size_window(app.pid)
                for index in range(12):
                    request(stream, token, "ui.move", {"x": 420 + index * 4, "y": 550})
                before = request(stream, token, "perf.stats")
                elapsed = []
                for index in range(move_count):
                    start = time.perf_counter()
                    request(stream, token, "ui.move", {"x": 350 + index * 5, "y": 550})
                    elapsed.append((time.perf_counter() - start) * 1000)
                after = request(stream, token, "perf.stats")
        finally:
            app.terminate()
            app.wait(timeout=10)
    adapter = []
    for path in directory.rglob("*.log"):
        adapter.extend(line for line in path.read_text(errors="replace").splitlines()
                       if any(phrase in line.lower() for phrase in (
                           "rendering with", "basic render driver", "graphics adapter chosen",
                           "graphics test start:", "graphics mode ", "gpu compositor")))
    return {"window": window, "first_response_ms": first_response_ms,
            "median_ms": statistics.median(elapsed), "p95_ms": sorted(elapsed)[(95 * move_count + 99) // 100 - 1],
            "moves_ms": elapsed, "before": before, "after": after, "adapter": list(dict.fromkeys(adapter))}


def main():
    result = {version: [] for version in VERSIONS}
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        executables = {version: unpack(version, root) for version in VERSIONS}
        for index, order in enumerate((VERSIONS, VERSIONS[::-1])):
            for version in order:
                print(f"Testing published FilmCraft {version}, round {index + 1}", flush=True)
                result[version].append(run(executables[version], root / f"profile-{version}-{index}", 19720 + index))
    Path("filmcraft-windows-release-comparison.json").write_text(json.dumps(result, indent=2))
    for version, trials in result.items():
        print(version, [{key: trial[key] for key in ("window", "median_ms", "p95_ms", "adapter")} for trial in trials])


if __name__ == "__main__":
    main()
