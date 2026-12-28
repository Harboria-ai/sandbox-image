"""Generate the root-owned runtime inventory once, without network access."""
from importlib.metadata import distributions
import json
import os
import platform
import shutil
import subprocess
import sys


def output(*args):
    return subprocess.check_output(args, text=True, timeout=30).strip()


version, arch = sys.argv[1:]
if output("dpkg", "--print-architecture") != arch:
    raise SystemExit("Architecture mismatch")

tools = {
    "python": platform.python_version(),
    "node": output("node", "--version").removeprefix("v"),
    "agent-browser": output("agent-browser", "--version").split()[-1],
    "chromium": output("chromium", "--version").split()[-1],
    "hyperframes": output("hyperframes", "--version"),
    "ffmpeg": output("ffmpeg", "-version").split()[2],
    "ffprobe": output("ffprobe", "-version").split()[2],
}
if shutil.which("fd"):
    tools["fd"] = output("fd", "--version").split()[-1]
if shutil.which("zstd"):
    tools["zstd"] = output("zstd", "-q", "--version")

manifest = {
    "schemaVersion": 1,
    "imageVersion": version,
    "architecture": arch,
    "tools": tools,
    "pythonPackages": {d.name: d.version for d in distributions()},
    "formats": ["webm-vp8", "mp4-h264-aac"],
    "headless": True,
    "installers": {name: bool(shutil.which(name)) for name in ("pip", "npm")},
    "paths": {"workspace": "/tmp", "downloads": os.environ["AGENT_BROWSER_DOWNLOAD_PATH"]},
}
data = json.dumps(manifest, sort_keys=True, separators=(",", ":"))
if len(data) + 1 > 4096:
    raise SystemExit("Capability manifest exceeds the reader's 4096-byte limit")
print(data)
