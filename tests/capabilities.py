"""Check the inventory against the installed tools and the running container."""
from importlib.metadata import distributions
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import tempfile
import unittest

from offline import run


class Capabilities(unittest.TestCase):
    def test_inventory(self):
        manifest = Path("/usr/local/share/sandbox/capabilities.json")
        for path in (manifest, manifest.parent, Path("/usr/local/bin/sandbox-info")):
            self.assertEqual(path.stat().st_uid, 0)
            self.assertFalse(os.access(path, os.W_OK))
        self.assertLessEqual(manifest.stat().st_size, 4096)
        self.assertEqual(run("sandbox-info"), manifest.read_text())
        data = json.loads(manifest.read_text())
        self.assertEqual(data["schemaVersion"], 1)
        self.assertEqual(data["imageVersion"], os.environ["IMAGE_VERSION"])
        self.assertEqual(data["architecture"], {"x86_64": "amd64", "aarch64": "arm64"}[platform.machine()])
        self.assertEqual(data["paths"], {"workspace": "/tmp", "downloads": "/tmp/downloads"})
        self.assertEqual(data["installers"], {"pip": False, "npm": False})
        self.assertEqual(data["formats"], ["webm-vp8", "mp4-h264-aac"])
        self.assertIs(data["headless"], True)
        self.assertEqual(data["pythonPackages"], {d.name: d.version for d in distributions()})
        tools = data["tools"]
        self.assertEqual(tools["python"], platform.python_version())
        for name in ("node", "agent-browser", "chromium", "hyperframes", "ffmpeg", "ffprobe", "fd", "zstd"):
            with self.subTest(tool=name):
                if name in ("fd", "zstd") and not shutil.which(name):
                    self.assertNotIn(name, tools)
                    continue
                self.assertRegex(tools[name], r"^\d+\.\d+[\w.+-]*$")
                flag = "-version" if name in ("ffmpeg", "ffprobe") else "--version"
                self.assertIn(tools[name], run(name, flag).splitlines()[0])

    def test_resources(self):
        small = os.environ.get("SMALL_CONTAINER") == "1"
        with tempfile.TemporaryDirectory() as directory:
            # Neither mode should read the environment into the output, import
            # workspace modules or invoke programs discovered through PATH.
            Path(directory, "json.py").write_text("raise RuntimeError('unexpected import')")
            env = dict(os.environ, PATH=directory, PYTHONPATH=directory, API_TOKEN="private-canary")
            for flags in ([], ["--resources"]):
                raw = subprocess.check_output(["/usr/local/bin/sandbox-info", *flags], cwd=directory,
                                              env=env, text=True, timeout=5)
                self.assertNotIn("private-canary", raw)
                data = json.loads(raw)
        self.assertEqual(set(data), {"cpuLimitCores", "memoryLimitBytes", "sharedMemoryFreeBytes",
                                     "workspaceFreeBytes"})
        self.assertGreater(data["workspaceFreeBytes"], 0)
        self.assertEqual(data["sharedMemoryFreeBytes"], (128 if small else 64) * 1024**2)
        cgroup = Path("/sys/fs/cgroup")
        cpu = (0.5 if small else 1) if (cgroup / "cpu.max").exists() else None
        memory = (512 if small else 2048) * 1024**2 if (cgroup / "memory.max").exists() else None
        self.assertEqual(data["cpuLimitCores"], cpu)
        self.assertEqual(data["memoryLimitBytes"], memory)


if __name__ == "__main__":
    unittest.main(verbosity=2)
