# Sandbox capabilities

Run `sandbox-info` to print the same JSON as
`/usr/local/share/sandbox/capabilities.json`. Both files belong to root. The
build generates the manifest offline after installing the runtime. Neither
command mode starts a browser, reads conversation files or needs network access.

## Manifest schema 1

The complete UTF-8 document, including its newline, fits in 4096 bytes.

| Key | Meaning |
| --- | --- |
| `schemaVersion` | Integer 1. Readers should ignore unsupported versions. |
| `imageVersion` | OCI version label, including the suffix for a rebuild. |
| `architecture` | Linux architecture, either `amd64` or `arm64`. |
| `tools` | Version strings for Python, Node, agent-browser, Chromium, HyperFrames, FFmpeg and ffprobe. Keys are lowercase. Optional tools include `fd` and `zstd`. |
| `pythonPackages` | Installed Python distribution names mapped to version strings. |
| `formats` | Formats exercised by the offline suite. `webm-vp8` covers browser recording and `mp4-h264-aac` covers video rendering. |
| `headless` | Boolean indicating a headless browser. |
| `installers` | Booleans for the availability of `pip` and `npm` commands. |
| `paths` | The default `workspace` is `/tmp`. Explicit downloads default to `/tmp/downloads`. Persistence depends on the caller's volume mounts. |

Treat this as a build inventory. Custom images can omit it or supply untrusted
data. Validate recognized fields and ignore unknown ones. Changes made after
startup do not update this file.

## Current resources

Run `sandbox-info --resources` for one JSON object with the following fields.

- `workspaceFreeBytes` and `sharedMemoryFreeBytes` report available filesystem
  space at `/tmp` and `/dev/shm`. Shared storage may reflect the host filesystem.
  These numbers do not guarantee a per-conversation quota.
- `cpuLimitCores` is the cgroup v2 CPU quota divided by the period.
  `memoryLimitBytes` is the visible cgroup v2 memory limit. The string
  `"max"` means the file specifies no limit. Parent groups can still impose one.
- An unavailable reading is JSON `null`. Free space can legitimately be zero.
