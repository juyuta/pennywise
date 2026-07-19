"""Executable entry point that boots Streamlit against bundled app sources."""
from __future__ import annotations

import sys
from pathlib import Path

from streamlit.web.cli import main as streamlit_main


def _resolve_app_script() -> Path:
    # Nuitka standalone puts included data files next to the executable.
    exe_dir = Path(sys.argv[0]).resolve().parent
    candidate = exe_dir / "app.py"
    if candidate.exists():
        return candidate

    # Fallback for running from source tree.
    return Path(__file__).resolve().with_name("app.py")


def main() -> None:
    app_script = _resolve_app_script()
    sys.argv = [
        "streamlit",
        "run",
        str(app_script),
        "--server.headless=true",
        "--browser.gatherUsageStats=false",
    ]
    raise SystemExit(streamlit_main())


if __name__ == "__main__":
    main()
