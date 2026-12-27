"""Sandbox entrypoint for the predicted-perps-week-01 submission.

Copies ``PREDICTED.json`` located alongside this script (falling back to the
current working directory) byte-for-byte to ``/output/PREDICTED.json``. The
live paper-trading bot in ``bot.py`` executes outside the scoring sandbox.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

SOURCE_NAME = "PREDICTED.json"
DEFAULT_OUTPUT = Path("/output/PREDICTED.json")


def find_source() -> Path | None:
    """Locate PREDICTED.json next to main.py, falling back to CWD."""
    candidates = [
        Path(__file__).resolve().parent / SOURCE_NAME,
        Path.cwd() / SOURCE_NAME,
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def main(output_path: Path = DEFAULT_OUTPUT) -> None:
    """Copy PREDICTED.json byte-for-byte to the sandbox output location."""
    src = find_source()
    if src is None:
        script_dir = Path(__file__).resolve().parent
        print(
            f"Error: {SOURCE_NAME} not found in {script_dir} or {Path.cwd()}",
            file=sys.stderr,
        )
        sys.exit(1)

    tmp_path: str | None = None
    try:
        payload = src.read_bytes()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(output_path.parent),
            prefix=f".{output_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            tmp.write(payload)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, output_path)
        os.chmod(output_path, 0o644)
        tmp_path = None
    except OSError as exc:
        print(
            f"Error copying {src} to {output_path}: {exc}",
            file=sys.stderr,
        )
        sys.exit(1)
    finally:
        if tmp_path is not None and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    print(f"Wrote {len(payload)} bytes from {src} to {output_path}", flush=True)


if __name__ == "__main__":
    main()
