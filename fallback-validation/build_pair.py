"""Build baseline and fallback candidate from one locked Windows checkout."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app", choices=("filmcraft", "soundcraft"))
    parser.add_argument("--base", required=True)
    parser.add_argument("--patch", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    output = args.output.resolve()
    patch = args.patch.read_bytes().replace(b"\r\n", b"\n")
    source = Path(os.environ["RUNNER_TEMP"]) / f"{args.app}-source"
    source.mkdir()
    git = ["git", "-c", "core.autocrlf=false", "-C", str(source)]
    subprocess.run(git + ["init"], check=True)
    subprocess.run(git + ["fetch", "--depth=1", "--no-tags",
                         f"https://github.com/storytold/{args.app}.git", args.base], check=True)
    subprocess.run(git + ["checkout", "--detach", "FETCH_HEAD"], check=True)
    actual_base = subprocess.check_output(git + ["rev-parse", "HEAD"], text=True).strip()
    if actual_base != args.base:
        raise RuntimeError(f"Expected {args.base}, got {actual_base}")

    target = Path(os.environ["RUNNER_TEMP"]) / f"{args.app}-target"
    env = {**os.environ, "CARGO_TARGET_DIR": str(target),
           "CARGO_PROFILE_RELEASE_LTO": "false", "CARGO_PROFILE_RELEASE_CODEGEN_UNITS": "16"}
    command = ["cargo", "build", "--locked", "--release", "-p", args.app, "--bin", args.app]
    build_info = {"app": args.app, "baseline_commit": actual_base,
                  "candidate_patch_sha256": hashlib.sha256(patch).hexdigest(),
                  "rustc": subprocess.check_output(["rustc", "-Vv"], text=True),
                  "release_lto": False, "release_codegen_units": 16, "binaries": {}}
    binary = f"{args.app}.exe"
    for variant in ("baseline", "candidate"):
        print(f"Building {args.app} {variant}", flush=True)
        if variant == "candidate":
            subprocess.run(git + ["apply", "--index", "--check", "-"], input=patch, check=True)
            subprocess.run(git + ["apply", "--index", "-"], input=patch, check=True)
            build_info["candidate_tree"] = subprocess.check_output(git + ["write-tree"], text=True).strip()
        subprocess.run(command, cwd=source, env=env, check=True)
        dest = output / variant / binary
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(target / "release" / binary, dest)
        with dest.open("rb") as built:
            build_info["binaries"][variant] = hashlib.file_digest(built, "sha256").hexdigest()
    (output / "build-info.json").write_text(json.dumps(build_info, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
