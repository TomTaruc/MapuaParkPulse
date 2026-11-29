# ParkPulse — Third-Party Attribution

## Automatic License Plate Recognition Reference

**Repository:** [Muhammad-Zeerak-Khan/Automatic-License-Plate-Recognition-using-YOLOv8](https://github.com/Muhammad-Zeerak-Khan/Automatic-License-Plate-Recognition-using-YOLOv8)
**Pinned revision:** `c4928a4f8c4ed92a225ee5da963e27f7947ce212`
**License:** MIT

Adapted components:
- YOLOv8 vehicle and plate detection pipeline
- Vehicle-to-plate spatial association logic
- OpenCV plate cropping and preprocessing
- EasyOCR integration for plate text reading

Modifications from the reference:
- Replaced the fixed sample-video loop with selectable webcam/video/synthetic inputs
- Replaced CSV handoff with a timestamped, authenticated event interface to the ParkPulse server
- Replaced a forced plate pattern with registry-independent OCR normalization; the registry is never used to rewrite a recognized plate or to boost its confidence
- Added a dedicated paper-plate mode that reads printed plates directly from webcam frames with no vehicle detection requirement
- Added optional QR sticker reading (the paper-plate policy does not require it)
- Added bay polygon vehicle-count observations for parking evidence
- Added entrance queue region vehicle counting
- Added explicit source-mode labelling so synthetic/manual events are never reported as live camera readings

## Ultralytics YOLOv8

**Repository:** [ultralytics/ultralytics](https://github.com/ultralytics/ultralytics)
**License:** AGPL-3.0 (open source) or Ultralytics Enterprise License (commercial)
**Licensing details:** https://www.ultralytics.com/license

Used for vehicle detection and optional license-plate detector inference.

> [!NOTE]
> AGPL-3.0 requires source disclosure for network-accessible deployments.
> For commercial or closed-source use, an Ultralytics Enterprise License is required.
> Academic and educational use should verify compliance with AGPL terms.

## EasyOCR

**Repository:** [JaidedAI/EasyOCR](https://github.com/JaidedAI/EasyOCR)
**License:** Apache-2.0

Used for optical character recognition on cropped license plate images. No paid OCR API is used.

## OpenCV

**Repository:** [opencv/opencv](https://github.com/opencv/opencv)
**License:** Apache-2.0

Used for image processing, QR code decoding, and video capture.

## NumPy

**Repository:** [numpy/numpy](https://github.com/numpy/numpy)
**License:** BSD-3-Clause

Used for image arrays and bay/queue polygon point tests.

## Dependency summary

| Component | License | Notes |
|---|---|---|
| ANPR reference code | MIT | Attribution required |
| Ultralytics YOLOv8 | AGPL-3.0 | Network copyleft; enterprise license for commercial use |
| YOLOv8 pretrained weights | Ultralytics terms | Separate from code license |
| EasyOCR | Apache-2.0 | Permissive |
| OpenCV | Apache-2.0 | Permissive |
| NumPy | BSD-3-Clause | Permissive |

No SORT tracker is bundled or required; the worker uses per-frame detection with
dwell confirmation instead. Before redistribution or university sale, verify the
combined license obligations (especially AGPL-3.0 from Ultralytics) and the
separate terms of pretrained model weights.

## V2 implementation notes

- The V2 changes are original integration work on top of the adapted ANPR
  reference. They separate recognition provenance (`live_ocr`, replay, synthetic,
  manual) from simulated physical steps (`simulated_barrier`,
  `simulated_crossing`, `inferred_parking`, `inferred_release`).
- No physical barrier, vehicle detector, crossing sensor, or SORT tracker was
  added. Actual non-simulated crossing is explicitly rejected by the server.
- Camera credentials remain server/worker-side; browser clients receive no keys.
  Structured server decisions such as `LANE_BUSY` (HTTP 409) are counted as
  delivered; only transport failures consume bounded retries with a stable event
  ID per observation.
- The deterministic Python suite uses local fake OpenCV/OCR/torch substitutes,
  so it passes in a clean environment without those optional packages. Those
  tests verify event contracts and control flow, not optical plate recognition.
  Physical printed-plate webcam validation remains an owner-performed demo.
