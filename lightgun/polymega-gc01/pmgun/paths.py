"""Where the program lives and how to start its tools, as scripts or as the packaged app."""
import os
import sys

FROZEN = bool(getattr(sys, "frozen", False))
_TOOLS = {"demo": "demo.py", "driver": "gundriver.py"}


def app_dir():
    """The folder that holds profiles/, calibration.json and captures/: next to the
    .exe in the packaged app, the project folder otherwise. Nothing is written elsewhere."""
    if FROZEN:
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def tool_command(tool):
    """Command line that starts 'demo' or 'driver'."""
    if FROZEN:
        cli = os.path.join(app_dir(), "pmgun-cli.exe" if sys.platform.startswith("win") else "pmgun-cli")
        return [cli, tool]
    return [sys.executable, "-u", os.path.join(app_dir(), _TOOLS[tool])]
