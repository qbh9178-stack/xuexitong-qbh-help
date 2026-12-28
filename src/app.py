"""Unified entry point for GUI and --cli (source or PyInstaller)."""

from __future__ import annotations

import os
import sys
import traceback
from pathlib import Path


def prepare_runtime() -> Path:
    if getattr(sys, "frozen", False):
        data_dir = Path(sys.executable).resolve().parent / "data"
    else:
        data_dir = Path(__file__).resolve().parent.parent / "data"
    temp = data_dir / "temp"
    temp.mkdir(parents=True, exist_ok=True)
    os.environ["TEMP"] = str(temp)
    os.environ["TMP"] = str(temp)
    try:
        if sys.stdout is None:
            sys.stdout = open(temp / "stdout.log", "a", encoding="utf-8")
        if sys.stderr is None:
            sys.stderr = open(temp / "stderr.log", "a", encoding="utf-8")
    except Exception:
        pass
    return data_dir


def main() -> int:
    data_dir = prepare_runtime()
    here = Path(__file__).resolve().parent
    if str(here) not in sys.path:
        sys.path.insert(0, str(here))

    try:
        if "--cli" in sys.argv:
            from cli import main as cli_main

            args = [x for x in sys.argv[1:] if x != "--cli"]
            return cli_main(args)

        from gui import launch_gui

        launch_gui()
        return 0
    except Exception:
        err_file = data_dir / "startup-error.log"
        err_file.parent.mkdir(parents=True, exist_ok=True)
        err_file.write_text(traceback.format_exc(), encoding="utf-8")
        raise


if __name__ == "__main__":
    raise SystemExit(main())
