"""Backward-compatible launcher for running the server directly via `python server.py`."""

from pathlib import Path
import sys

_SRC = str(Path(__file__).resolve().parent / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from win_agent_mcp.server import main, mcp  # noqa: E402, F401

if __name__ == "__main__":
    main()
