#!/bin/sh
set -eu
. /build/downloads.env
case "$1" in
  amd64) checksum=$FFMPEG_AMD64_SHA256 ;;
  arm64) checksum=$FFMPEG_ARM64_SHA256 ;;
  *) echo "Unsupported architecture: $1" >&2; exit 1 ;;
esac

cd /tmp
apt-get download "ffmpeg=$FFMPEG_VERSION"
printf '%s  %s\n' "$checksum" ffmpeg_*.deb | sha256sum --check
apt-get install -y --no-install-recommends ./ffmpeg_*.deb
rm ffmpeg_*.deb

# The .deb accepts newer shared libraries. A rebuild must not silently mix
# them with the pinned tools and the sources of a different FFmpeg release.
dpkg-query -W -f='${source:Package}=${source:Version}\n' > installed-sources
awk -F= -v expected="$FFMPEG_VERSION" '
  $1 == "ffmpeg" && $2 != expected {
    print "Unexpected FFmpeg source version: " $2 ", expected " expected
    exit 1
  }
' installed-sources >&2
rm installed-sources

# Use APT's signed source indexes and keep the exact Ubuntu sources, including
# the distribution patches, alongside FFmpeg and its GPL codecs and filters.
mkdir -p /usr/local/share/sandbox/ffmpeg-sources
cd /usr/local/share/sandbox/ffmpeg-sources
dpkg-query -W -f='${source:Package}=${source:Version}\n' \
  ffmpeg libx264-165 libx265-215 libxvidcore4 librubberband3 libvidstab1.1 libvpx12 \
  libcdio-cdda2t64 libcdio19t64 libdvdnav4 libdvdread8t64 libfftw3-double3 libzvbi0t64 > versions
xargs apt-get source --download-only < versions
