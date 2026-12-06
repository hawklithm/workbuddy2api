"""Use the official CodeArts CLI without importing IDE sessions."""

import argparse
import os
from pathlib import Path
import shutil
import subprocess


def _find_cli() -> str | None:
    # Do not run an executable from the current checkout via Windows PATH lookup.
    cwd = Path.cwd().resolve()
    locations = []
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        path = Path(entry.strip('"'))
        if path.is_absolute() and path.resolve() != cwd:
            locations.append(str(path))
    if not locations:
        return None
    name = "codearts.exe" if os.name == "nt" else "codearts"
    resolved = shutil.which(name, path=os.pathsep.join(locations))
    return resolved if resolved and Path(resolved).resolve().parent != cwd else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CodeArts official CLI authorization")
    parser.add_argument("action", choices=("console-login", "check"))
    args = parser.parse_args(argv)
    exe = _find_cli()
    if not exe:
        print("Official CodeArts CLI not found on PATH.")
        return 2
    if args.action == "console-login":
        # All interaction and credential storage stay with the official CLI.
        try:
            result = subprocess.run([exe, "console", "login"], check=False)
        except OSError:
            print("Could not start the official CodeArts CLI.")
            return 2
        return 0 if result.returncode == 0 else 1

    if not all(os.environ.get(name, "").strip() for name in ("CODEARTS_CLI_AK", "CODEARTS_CLI_SK")):
        print("Set both CODEARTS_CLI_AK and CODEARTS_CLI_SK in this terminal.")
        return 2
    try:
        result = subprocess.run(
            [exe, "models"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=30, check=False,
        )
    except subprocess.TimeoutExpired:
        print("CodeArts model-list check timed out.")
        return 1
    except OSError:
        print("Could not start the official CodeArts CLI.")
        return 2
    if result.returncode != 0:
        print("CodeArts model-list check failed. Check authorization and service access locally.")
        return 1
    print("CodeArts model-list command succeeded. Inference was not tested.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
