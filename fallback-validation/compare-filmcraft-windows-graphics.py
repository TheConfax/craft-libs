"""Compare local Windows builds with the same native FilmCraft control workload."""

import argparse
import json
from pathlib import Path
import runpy
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--rounds", type=int, default=2)
    parser.add_argument("--moves", type=int, default=50)
    parser.add_argument("--explicit", action="store_true", help="Also verify candidate DX12 and software overrides")
    parser.add_argument("--output", type=Path, default=Path("filmcraft-windows-graphics-comparison.json"))
    args = parser.parse_args()
    if args.rounds < 1 or not 1 <= args.moves <= 50:
        parser.error("require at least one round and 1 to 50 moves")
    args.baseline = args.baseline.resolve()
    args.candidate = args.candidate.resolve()
    if not (args.baseline.is_file() and args.candidate.is_file()):
        parser.error("both executables must already exist")
    run = runpy.run_path(str(Path(__file__).with_name("compare-filmcraft-windows-releases.py")))["run"]
    cases = [
        ("baseline-auto", args.baseline, None, None),
        ("candidate-auto", args.candidate, None, None),
    ]
    if args.explicit:
        cases.extend((
            ("candidate-dx12-override", args.candidate, "dx12", None),
            ("candidate-software-mode", args.candidate, None, "software"),
        ))
    result = {label: [] for label, *_ in cases}
    with tempfile.TemporaryDirectory(prefix="filmcraft-graphics-") as temporary:
        root = Path(temporary)
        for index in range(args.rounds):
            order = cases if index % 2 == 0 else cases[::-1]
            for number, (label, exe, backend, graphics) in enumerate(order):
                print(f"Testing {label}, round {index + 1}", flush=True)
                trial = run(exe, root / f"{label}-{index}", 19720 + 4 * index + number,
                            backend=backend, graphics=graphics,
                            move_count=args.moves, startup_timeout=150)
                result[label].append(trial)
                args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
                print({key: trial[key] for key in ("window", "first_response_ms", "median_ms", "p95_ms", "adapter")}, flush=True)


if __name__ == "__main__":
    main()
