"""Compare two Windows app builds on one interactive desktop using native pointer input."""

import argparse
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import statistics
import subprocess
import tempfile
import time
import uuid


class Desktop:
    def __init__(self):
        self.user = ctypes.WinDLL("user32", use_last_error=True)
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        pointer = ctypes.POINTER
        self.user.EnumWindows.argtypes = [self.callback, wintypes.LPARAM]
        self.user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, pointer(wintypes.DWORD)]
        self.user.IsWindowVisible.argtypes = [wintypes.HWND]
        self.user.GetClientRect.argtypes = [wintypes.HWND, pointer(wintypes.RECT)]
        self.user.ClientToScreen.argtypes = [wintypes.HWND, pointer(wintypes.POINT)]
        self.user.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int,
                                           ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
        self.user.GetCursorPos.argtypes = [pointer(wintypes.POINT)]
        self.user.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
        self.user.SetForegroundWindow.argtypes = [wintypes.HWND]
        self.user.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        self.user.SendMessageTimeoutW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM,
                                                wintypes.LPARAM, wintypes.UINT, wintypes.UINT,
                                                pointer(ctypes.c_size_t)]
        self.user.SendMessageTimeoutW.restype = wintypes.LPARAM
        self.kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.kernel.OpenProcess.restype = wintypes.HANDLE
        self.kernel.GetProcessTimes.argtypes = [wintypes.HANDLE, *([pointer(wintypes.FILETIME)] * 4)]
        self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self.user.SetProcessDpiAwarenessContext.argtypes = [wintypes.HANDLE]
        self.user.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))

    def window(self, pid):
        windows = []

        @self.callback
        def collect(hwnd, _):
            owner = wintypes.DWORD()
            self.user.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if owner.value == pid and self.user.IsWindowVisible(hwnd):
                rect = wintypes.RECT()
                self.user.GetClientRect(hwnd, ctypes.byref(rect))
                if rect.right >= 400 and rect.bottom >= 280:
                    windows.append((rect.right * rect.bottom, hwnd))
            return True

        self.user.EnumWindows(collect, 0)
        return max(windows)[1] if windows else None

    def bounds(self, hwnd):
        width = min(self.user.GetSystemMetrics(0) - 32, 980)
        height = min(self.user.GetSystemMetrics(1) - 40, 700)
        if not self.user.SetWindowPos(hwnd, None, 12, 12, width, height, 0x14):
            raise ctypes.WinError(ctypes.get_last_error())
        self.user.SetForegroundWindow(hwnd)
        time.sleep(0.3)
        rect = wintypes.RECT()
        origin = wintypes.POINT()
        if not self.user.GetClientRect(hwnd, ctypes.byref(rect)) or not self.user.ClientToScreen(hwnd, ctypes.byref(origin)):
            raise ctypes.WinError(ctypes.get_last_error())
        return origin, rect

    def cpu_seconds(self, handle):
        created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
        if not self.kernel.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                           ctypes.byref(kernel), ctypes.byref(user)):
            raise ctypes.WinError(ctypes.get_last_error())
        ticks = sum((item.dwHighDateTime << 32) + item.dwLowDateTime for item in (kernel, user))
        return ticks * 1e-7

    def message_ms(self, hwnd, timeout=250):
        result = ctypes.c_size_t()
        start = time.perf_counter()
        # WM_NULL is a bounded native message round trip, not a display or frame timestamp.
        responded = self.user.SendMessageTimeoutW(hwnd, 0, 0, 0, 2, timeout, ctypes.byref(result))
        return (time.perf_counter() - start) * 1000 if responded else None


def host_info():
    command = """
    $computer = Get-CimInstance Win32_ComputerSystem
    $system = Get-CimInstance Win32_OperatingSystem
    [ordered]@{
        manufacturer = $computer.Manufacturer
        model = $computer.Model
        memory_gib = [math]::Round($computer.TotalPhysicalMemory / 1GB, 1)
        cpu = @(Get-CimInstance Win32_Processor | Select-Object -ExpandProperty Name)
        windows = $system.Version
        graphics = @(Get-CimInstance Win32_VideoController | Select-Object Name, DriverVersion)
        remote_session = [System.Environment]::GetEnvironmentVariable('SESSIONNAME')
    } | ConvertTo-Json -Depth 4 -Compress
    """
    return json.loads(subprocess.check_output(
        ["powershell.exe", "-NoProfile", "-Command", command], text=True, timeout=25
    ))


def interval(desktop, handle, operation):
    before = desktop.cpu_seconds(handle)
    start = time.perf_counter()
    operation()
    end = time.perf_counter()
    elapsed = end - start
    cpu = desktop.cpu_seconds(handle) - before
    return {"start_qpc_ms": start * 1000, "end_qpc_ms": end * 1000, "wall_seconds": elapsed,
            "cpu_seconds": cpu, "mean_cpu_cores": cpu / elapsed}


def read_graphics(profile):
    phrases = ("adapter chosen", "window draws with", "wgpu adapter:", "software rasterizer detected",
               "gpu compositor", "using hardware opengl", "graphics attempt", "graphics fallback")
    lines = {}
    for path in profile.rglob("*.log"):
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if any(phrase in line.lower() for phrase in phrases):
                lines[line] = None
    return list(lines)


def measure(desktop, app, binary, profile, backend, idle_seconds, moves, presentmon, csv_path):
    profile.mkdir()
    command = [str(binary)]
    env = {**os.environ,
           "RUST_LOG": "warn,filmcraft=info,filmcraft_gpu=info,filmcraft_ui_egui=info,"
                       "soundcraft=info,craft_gpu::device::windows=info,egui_wgpu=debug"}
    env.pop("WGPU_BACKEND", None)
    env.pop("WGPU_DX12_COMPILER", None)
    if backend != "auto":
        env["WGPU_BACKEND"] = backend
    if app == "filmcraft":
        command.extend(["--empty", "--no-recover", "--data-dir", str(profile)])
    else:
        env["SOUNDCRAFT_CONFIG_DIR"] = str(profile)
        command.append("--no-audio")

    hwnd = None
    handle = None
    capture = None
    pointer = wintypes.POINT()
    save_pointer = desktop.user.GetCursorPos(ctypes.byref(pointer))
    with (profile / "console.log").open("wb") as log:
        started = time.perf_counter()
        process = subprocess.Popen(command, cwd=binary.parent, env=env, stdout=log, stderr=log)
        try:
            while hwnd is None and time.perf_counter() - started < 70:
                if process.poll() is not None:
                    raise RuntimeError(f"{binary.name} exited during startup ({process.returncode})")
                hwnd = desktop.window(process.pid)
                if hwnd is None:
                    time.sleep(0.1)
            if hwnd is None or desktop.message_ms(hwnd, timeout=5000) is None:
                raise RuntimeError(f"{binary.name} did not open a responsive editor window")
            startup = time.perf_counter() - started
            handle = desktop.kernel.OpenProcess(0x1000, False, process.pid)
            if not handle:
                raise ctypes.WinError(ctypes.get_last_error())
            origin, rect = desktop.bounds(hwnd)
            desktop.user.SetCursorPos(max(0, origin.x - 12), max(0, origin.y - 12))
            if presentmon:
                capture = subprocess.Popen(
                    [str(presentmon), "--process_id", str(process.pid), "--output_file", str(csv_path),
                     "--qpc_time_ms", "--v2_metrics", "--no_console_stats", "--terminate_on_proc_exit",
                     "--session_name", f"Craft-{uuid.uuid4().hex}"],
                    stdout=log, stderr=log,
                )
            time.sleep(3)
            idle = interval(desktop, handle, lambda: time.sleep(idle_seconds))
            latencies = []

            def hover():
                for index in range(moves):
                    x = origin.x + rect.right * (25 + index % 50) // 100
                    y = origin.y + rect.bottom * (64 + index % 5) // 100
                    if not desktop.user.SetCursorPos(x, y):
                        raise ctypes.WinError(ctypes.get_last_error())
                    latencies.append(desktop.message_ms(hwnd))
                    time.sleep(0.05)

            active = interval(desktop, handle, hover)
            if process.poll() is not None:
                raise RuntimeError(f"{binary.name} exited during the trial ({process.returncode})")
        finally:
            if save_pointer:
                desktop.user.SetCursorPos(pointer.x, pointer.y)
            if handle:
                desktop.kernel.CloseHandle(handle)
            if process.poll() is None and hwnd:
                desktop.user.PostMessageW(hwnd, 0x10, 0, 0)
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=10)
            if capture:
                try:
                    capture.wait(timeout=7)
                except subprocess.TimeoutExpired:
                    capture.terminate()
                    capture.wait(timeout=5)
    successful = [value for value in latencies if value is not None]
    return {"startup_seconds": startup, "client_px": [rect.right, rect.bottom], "idle": idle, "hover": active,
            "message_ms": latencies, "median_message_ms": statistics.median(successful) if successful else None,
            "message_timeouts": moves - len(successful), "graphics": read_graphics(profile),
            "presentmon_csv": csv_path.name if capture and capture.returncode == 0 and csv_path.is_file() else None}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app", choices=("filmcraft", "soundcraft"))
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--backend", choices=("auto", "dx12", "gl", "vulkan"), default="auto")
    parser.add_argument("--rounds", type=int, default=4)
    parser.add_argument("--idle-seconds", type=float, default=20)
    parser.add_argument("--moves", type=int, default=120)
    parser.add_argument("--presentmon", type=Path, help="optional PresentMon 2.x console executable")
    args = parser.parse_args()
    if min(args.rounds, args.idle_seconds, args.moves) <= 0:
        parser.error("trial durations and counts must be positive")

    desktop = Desktop()
    variants = {"baseline": args.baseline.resolve(strict=True), "candidate": args.candidate.resolve(strict=True)}
    result = {"app": args.app, "backend_request": args.backend, "host": host_info(),
              "binary_sha256": {}, "trials": []}
    for variant, binary in variants.items():
        with binary.open("rb") as file:
            result["binary_sha256"][variant] = hashlib.file_digest(file, "sha256").hexdigest()

    args.output.parent.mkdir(parents=True, exist_ok=True)
    presentmon = args.presentmon.resolve(strict=True) if args.presentmon else None
    with tempfile.TemporaryDirectory(prefix="craft-native-benchmark-") as directory:
        root = Path(directory)
        for index in range(args.rounds):
            order = list(variants) if index % 2 == 0 else list(reversed(variants))
            for variant in order:
                print(f"{args.app} {variant} round {index + 1}", flush=True)
                profile = root / f"{index}-{variant}"
                csv_path = args.output.with_name(f"{args.output.stem}-{index + 1}-{variant}.csv").resolve()
                try:
                    trial = measure(desktop, args.app, variants[variant], profile,
                                    args.backend, args.idle_seconds, args.moves, presentmon, csv_path)
                except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                    trial = {"error": str(error), "graphics": read_graphics(profile)}
                result["trials"].append({"variant": variant, "round": index + 1, **trial})
                args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    if any("error" in trial for trial in result["trials"]):
        raise SystemExit("A benchmark trial failed. See the JSON output.")
    if len({tuple(trial["client_px"]) for trial in result["trials"]}) != 1:
        raise SystemExit("Window sizes differed. See the JSON output.")


if __name__ == "__main__":
    main()
