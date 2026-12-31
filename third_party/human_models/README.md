# Local human detail models

Source: [OpenCV Zoo](https://github.com/opencv/opencv_zoo/tree/80711adb4b659eaf6d1329a9864e821eb87761b6/models).
Run `runtime\python.exe scripts\fetch_human_models.py` to download the pinned, SHA256-verified
ONNX files into `models/`. No images leave the computer for these detectors.

* `face_detection_yunet_2023mar.onnx`: YuNet, MIT; see `YuNet-LICENSE.txt`.
* `palm_detection_mediapipe_2023feb.onnx`: MediaPipe palm, Apache-2.0; see `Palm-LICENSE.txt`.
* `src/gorgona/ai/human_parts.py` adapts palm preprocessing/decoding from OpenCV Zoo's
  `mp_palmdet.py` at the above revision. Modifications: generate anchors instead of embedding
  2016 constants, use ONNX Runtime CPU, correct NMS xywh geometry, crop scanning, clipping,
  duplicate suppression and serialized access. Original project: OpenCV Zoo contributors.

These are face/palm detectors, not identity, fall, pose or complete head detectors. A back of
the head, obscured fingers, infrared glare, motion blur, insufficient pixels or a fully hidden
person can be missed. Event metadata distinguishes `face` and `hand` evidence from a body box.
