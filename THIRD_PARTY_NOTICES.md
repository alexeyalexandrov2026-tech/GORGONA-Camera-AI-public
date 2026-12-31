# GORGONA distribution notices

GORGONA source is licensed under GNU Affero General Public License version 3 only.
The complete licence is in LICENSE. Corresponding source, tests, configuration
templates, export recipes and build scripts are in source/GORGONA-source.zip.
source/manifest.json identifies the exact release commit and archive SHA-256.
Installed model files are included in the distribution; they are not camera data.

## Ultralytics models

yolov8n.onnx, yolo11s.onnx and yolo11s_b5.onnx are exports of Ultralytics pretrained
COCO models. Copyright Ultralytics contributors; AGPL-3.0. The licence is in LICENSE.
Upstream source and official weights: https://github.com/ultralytics/ultralytics
and https://github.com/ultralytics/assets . Export recipe: scripts/export_model.py
in the corresponding source archive. No privately trained weights are bundled.

## Local face and palm models

OpenCV Zoo contributors: pinned upstream revision and preprocessing modifications
are described in third_party/human_models/README.md. YuNet is MIT licensed
(YuNet-LICENSE.txt); MediaPipe palm detection is Apache-2.0 (Palm-LICENSE.txt).
Those notices and licences are preserved in third_party/human_models/.

## FFmpeg

The included FFmpeg build is LGPL, not GPL; its licence, build configuration and
upstream source provenance remain in third_party/ffmpeg/. Run ffmpeg.exe -L and
ffmpeg.exe -buildconf to inspect this binary. Source: https://ffmpeg.org/ .
The application calls the executables as separate processes.
third_party/ffmpeg/source/ contains the FFmpeg source at the binary's embedded
commit, upstream build recipes from its build date and checksums in sources.json.
The binary does not embed a build-recipe commit; that distinction is recorded
explicitly. Build recipes describe the optional dependencies and their upstream
source locations. Retain these component sources and notices when redistributing.

## Runtime and desktop dependencies

CPython: Python Software Foundation licence, https://www.python.org/psf/license/ .
ONNX Runtime: Microsoft and contributors, MIT, https://github.com/microsoft/onnxruntime .
Electron: Electron contributors, MIT; desktop/LICENSE and desktop/LICENSES.chromium.html
contain Electron and Chromium notices. https://github.com/electron/electron .
cloudflared: Cloudflare and contributors, Apache-2.0,
https://github.com/cloudflare/cloudflared .
Python package licences remain in their bundled distribution metadata and package
directories. Exact versions are recorded in requirements-runtime.lock.

## Distribution review for direct Windows releases

The customer package is distributed with its corresponding source under
AGPL-3.0-only. Open the Source link in the dashboard or extract
source/GORGONA-source.zip. Retain the license, notices, model files,
export scripts, dependency locks and component sources when redistributing.
The ONNX detector exports use public pretrained weights. Their use in this
open-source distribution does not grant a proprietary redistribution license.
The inventory records the component paths, origins and license references.
FFmpeg is a separate shared LGPL build. See third_party/ffmpeg/source/sources.json
for the source revision and build recipe archive. The packaged configuration
disables libx265. Model fixture and transport checks do not establish accuracy
in any particular installation.
