"""Sandbox entrypoint for predicted-perps-week-01.

Copies the bind receipt PREDICTED.json next to this file (or in the
working directory) to /output/PREDICTED.json, byte for byte. Nothing
else is scored; the live bot runs on our own infrastructure.
"""

from pathlib import Path
import sys


def main() -> int:
    here = Path(__file__).resolve().parent / "PREDICTED.json"
    cwd = Path.cwd() / "PREDICTED.json"

    if here.is_file():
        src = here
    elif cwd.is_file():
        src = cwd
    else:
        print(
            f"Error: PREDICTED.json not found at {here} or {cwd}",
            file=sys.stderr,
        )
        return 1

    data = src.read_bytes()
    dst = Path("/output/PREDICTED.json")
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(data)
    print(f"wrote {dst} ({len(data)} bytes) from {src}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
