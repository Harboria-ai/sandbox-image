"""Use a fresh Docker volume as the conversation's persistent /tmp."""
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import time
import unittest

from offline import run, serve


WORKSPACE = Path("/tmp")
DOCUMENT = WORKSPACE / "agent-browser-chrome-user-document"
PAGE = b"""<p id="marker"></p><a id="save" download="report.txt">Save</a>
<script>
const name = location.search.slice(1);
if (name) {
    localStorage.setItem("name", name);
    document.cookie = "name=" + name;
}
document.querySelector("#marker").textContent = document.cookie + "/" + localStorage.getItem("name");
document.querySelector("#save").href = "data:text/plain," + name;
</script>"""


class BrowserWorkspace(unittest.TestCase):
    def browser(self, name, *args):
        downloads = WORKSPACE / "downloads" / name
        downloads.mkdir(parents=True, exist_ok=True)
        result = json.loads(run("agent-browser", "--session", name, "--download-path",
                                str(downloads), "--json", *args))
        self.assertTrue(result["success"], result)
        return result["data"]

    def exercise(self):
        self.assertEqual(tempfile.gettempdir(), "/tmp", "Keep the normal Python temporary directory")
        DOCUMENT.write_text("keep this file")
        with serve(PAGE, "text/html") as url:
            for name in ("first", "second"):
                self.browser(name, "open", url)
                self.assertEqual(self.browser(name, "get", "text", "#marker")["text"], "/null")
                self.browser(name, "open", f"{url}/?{name}")
                self.browser(name, "click", "#save")
                download = WORKSPACE / "downloads" / name / "report.txt"
                for _ in range(100):
                    if download.exists():
                        break
                    time.sleep(0.05)
                self.assertEqual(download.read_text(), name)
            self.browser("second", "close")
            self.browser("first", "open", url)
            self.assertEqual(self.browser("first", "get", "text", "#marker")["text"], "name=first/first")
            self.browser("first", "screenshot", "/tmp/page.png")
            private = Path("/opt/browser-tmp")
            self.assertEqual(private.stat().st_uid, os.getuid())
            self.assertEqual(stat.S_IMODE(private.stat().st_mode), 0o700)
            self.assertTrue(any(private.glob("agent-browser-chrome-*")))
            self.assertFalse(any(p.is_dir() for p in WORKSPACE.glob("agent-browser-chrome-*")))
            # Leave the first browser running when Docker tears down the container.

    def remount(self):
        self.assertEqual(DOCUMENT.read_text(), "keep this file")
        self.assertGreater((WORKSPACE / "page.png").stat().st_size, 0)
        for name in ("first", "second"):
            self.assertEqual((WORKSPACE / "downloads" / name / "report.txt").read_text(), name)
        self.assertEqual(list(WORKSPACE.glob("agent-browser-chrome-*")), [DOCUMENT])


if __name__ == "__main__":
    unittest.main(defaultTest=f"BrowserWorkspace.{sys.argv[1]}", argv=sys.argv[:1], verbosity=2)
