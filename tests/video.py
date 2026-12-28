"""Run the chat video workflow in a fresh sandbox as the runtime user."""
from array import array
import json
import os
from pathlib import Path
import random
import shutil
import socket
import subprocess
import tempfile
import time
import unittest
import wave

from PIL import Image


def write_project(root):
    # A quiet, reproducible noise signal makes a silent or missing mix detectable.
    (root / "assets").mkdir()
    noise = random.Random(1)
    with wave.open(str(root / "assets/noise.wav"), "wb") as track:
        track.setparams((1, 2, 48000, 0, "NONE", ""))
        track.writeframes(array("h", (noise.randint(-2048, 2048) for _ in range(48000))))
    (root / "index.html").write_text("""<!doctype html>
<html><head>
<script src="https://cdn.jsdelivr.net/npm/gsap@3.15.0/dist/gsap.min.js"></script>
<style>
@font-face { font-family: "Video Sans"; src: local("Noto Sans Regular"); font-weight: 400 }
#root { position: absolute; inset: 0; background: #102840; color: white; font: 48px "Video Sans" }
#title { position: absolute; left: 80px; top: 120px }
</style></head>
<body>
<div id="root" data-composition-id="main" data-start="0" data-duration="1" data-width="640" data-height="360">
  <div id="title" class="clip" data-start="0" data-duration="1" data-track-index="0"><div id="label">Video</div></div>
  <audio id="sound" class="clip" src="assets/noise.wav" data-start="0" data-duration="1" data-track-index="1"></audio>
</div>
<script>
window.__timelines = window.__timelines || {};
const tl = gsap.timeline({ paused: true });
tl.fromTo("#label", { x: 0 }, { x: 240, duration: 0.9 }, 0);
window.__timelines["main"] = tl;
</script>
</body></html>""")


class Video(unittest.TestCase):
    def test_video(self):
        check_egress = os.environ.get("CHECK_EGRESS") == "1"
        if check_egress:
            # Docker's default bridge sends DNS over this interface too.
            (route,) = json.loads(subprocess.check_output(["ip", "-j", "route", "show", "default"]))
            self.assertNotEqual(route["dev"], "lo")
            counter = Path("/sys/class/net") / route["dev"] / "statistics/tx_packets"
            # Docker announces the bridge address by ARP at startup and again
            # after one and two seconds. Start measuring before the first CLI call.
            time.sleep(3)
            before = int(counter.read_text())

        for tool in ("hyperframes", "ffmpeg", "ffprobe"):
            self.assertIsNotNone(shutil.which(tool), f"{tool} missing from PATH")
        with tempfile.TemporaryDirectory() as directory:
            self.render(Path(directory), check_egress)

        if check_egress:
            self.assertEqual(int(counter.read_text()), before, "Video commands sent external packets")
            # Verify that a datagram to the local bridge gateway advances the counter.
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.sendto(b"test", (route["gateway"], 59999))
            self.assertGreater(int(counter.read_text()), before, "Packet counter did not see the probe")

    def render(self, root, check_egress):
        def run(*args, **kwargs):
            result = subprocess.run(args, cwd=root, capture_output=True, timeout=120, **kwargs)
            self.assertEqual(result.returncode, 0, (args, result.stderr, result.stdout))
            return result.stdout

        self.assertRegex(run("hyperframes", "--version"), rb"\b0\.10\.29\b")
        write_project(root)
        # Follow the chat guide offline. On the bridge, CI must not hide update checks.
        run("hyperframes", "check", "--json", env=None if check_egress else {**os.environ, "CI": "1"})
        snapshot = ("hyperframes", "snapshot", "--at", "0,0.45,0.96", "--no-end", "--json")
        # Observe Puppeteer's temporary profile before it gets cleaned up.
        # Pass the original arguments through to the real browser unchanged.
        launcher = root / "launch-chromium"
        profiles = root / "profiles"
        launcher.write_text(f"""#!/bin/sh
for arg in "$@"; do
    case "$arg" in --user-data-dir=*) echo "${{arg#*=}}" >> "{profiles}";; esac
done
exec /usr/local/bin/chromium "$@"
""")
        launcher.chmod(0o700)
        preview = json.loads(run(*snapshot, env={**os.environ, "HYPERFRAMES_BROWSER_PATH": str(launcher)}))
        observed = profiles.read_text().splitlines()
        self.assertTrue(observed)
        for path in observed:
            self.assertTrue(Path(path).is_relative_to("/opt/browser-tmp"), path)
        with Image.open(preview["contactSheets"][0]) as sheet:
            sheet.verify()

        video = root / "video.mp4"
        run("hyperframes", "render", "--workers", "1", "--strict", "--no-best-effort", "-o", video)
        info = json.loads(run("ffprobe", "-v", "error", "-count_frames", "-show_entries",
                              "stream=codec_name,width,height,nb_read_frames:format=duration", "-of", "json", video))
        streams = {stream["codec_name"]: stream for stream in info["streams"]}
        self.assertEqual(set(streams), {"h264", "aac"})
        h264 = streams["h264"]
        self.assertEqual((h264["width"], h264["height"], int(h264["nb_read_frames"])), (640, 360, 30))
        self.assertAlmostEqual(float(info["format"]["duration"]), 1, delta=0.04)
        # The white label moves 240 pixels to the right over a dark background.
        frames = run("ffmpeg", "-v", "error", "-xerror", "-i", video, "-vf", "scale=160:90",
                     "-pix_fmt", "gray", "-f", "rawvideo", "-")

        def label_x(frame):
            left = min((i % 160 for i, pixel in enumerate(frame) if pixel > 150), default=None)
            self.assertIsNotNone(left, "The label is missing")
            return left

        shift = label_x(frames[-160 * 90:]) - label_x(frames[:160 * 90])
        self.assertAlmostEqual(shift, 60, delta=2, msg="The label did not move as expected")
        audio = run("ffmpeg", "-v", "error", "-xerror", "-i", video, "-map", "0:a",
                    "-ac", "1", "-ar", "48000", "-f", "s16le", "-")
        samples = array("h", audio)
        self.assertAlmostEqual(len(samples), 48000, delta=1024)  # Allow one AAC frame of padding.
        self.assertGreater(max(samples), 100, "The decoded AAC track is silent")

        comparison = json.loads(run(*snapshot, "--against", video))
        pairs = list(Path(comparison["outputDir"]).glob("pair-*.jpg"))
        self.assertEqual(len(pairs), 3, comparison)
        for pair in pairs:
            with Image.open(pair) as image:
                image.verify()


if __name__ == "__main__":
    unittest.main(verbosity=2)
