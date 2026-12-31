# Bundled FFmpeg

FFmpeg n8.1.2-52-g5a03dfa0f6-20260913, Windows x64 LGPL shared build from BtbN.

- Project: https://ffmpeg.org/
- Builder and component build recipes: https://github.com/BtbN/FFmpeg-Builds
- Variant: win64-lgpl-shared-8.1
- Archive: https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-n8.1-latest-win64-lgpl-shared-8.1.zip
- Archive SHA256: 4e2837040919c282046c72abe06b5b5b399ad6bd595b838165c578bb56fd296e
- FFmpeg source: https://github.com/FFmpeg/FFmpeg/tree/5a03dfa0f6
- License: LICENSE.txt, LGPL version 3 or later, verified with ffmpeg -L.

The archive URL is rolling: verify this exact checksum before replacing binaries. A new archive
requires a provenance update and codec tests. FFmpeg runs as a separate executable; its binaries
and DLLs may be replaced together with a compatible LGPL build. GORGONA records H.264 using
OpenH264 without requiring GPL-only libx264.

Before public redistribution, retain notices and provide the corresponding component sources
under their licenses. This local installer has not been publicly published.
