"""Record local OCR evidence for selected table regions, without claiming table recovery."""

from __future__ import annotations

import argparse
import importlib.metadata
import time
from pathlib import Path

from .common import atomic_json, digest_file, read_json, safe_source


def probe(batch: Path, identifiers: set[str], output: Path) -> dict:
    from PIL import Image
    from rapidocr import RapidOCR

    pages = read_json(batch / "pages.json")
    selected = [page for page in pages if page["id"] in identifiers]
    if {page["id"] for page in selected} != identifiers:
        raise ValueError("unknown_page_id")
    if output.exists():
        raise ValueError("ocr_output_exists_use_a_new_directory")
    output.mkdir(parents=True)
    engine = RapidOCR()
    records = []
    for page in selected:
        preview = safe_source(batch, page["preview"])
        with Image.open(preview) as image:
            for element in page["elements"]:
                if element["kind"] != "table" or not element.get("bbox"):
                    continue
                left, top, right, bottom = element["bbox"]
                box = (
                    max(0, int(left * image.width) - 4),
                    max(0, int(top * image.height) - 4),
                    min(image.width, int(right * image.width) + 5),
                    min(image.height, int(bottom * image.height) + 5),
                )
                name = f"{page['id']}-{element['id']}.png"
                crop = output / name
                image.crop(box).save(crop)
                started = time.monotonic()
                result = engine(str(crop))
                elapsed = time.monotonic() - started
                texts = list(result.txts) if result.txts is not None else []
                boxes = result.boxes.tolist() if result.boxes is not None else []
                scores = (
                    [float(score) for score in result.scores] if result.scores is not None else []
                )
                records.append(
                    {
                        "id": page["id"],
                        "source": page["source"],
                        "page": page["page"],
                        "source_sha256": page["source_sha256"],
                        "element_id": element["id"],
                        "preview_sha256": digest_file(preview),
                        "crop": name,
                        "crop_sha256": digest_file(crop),
                        "crop_pixels": box,
                        "boxes_in_crop_pixels": boxes,
                        "texts": texts,
                        "scores": scores,
                        "elapsed_seconds": round(elapsed, 3),
                    }
                )
                print(
                    f"{page['id']} {element['id']}: {len(texts)} text boxes, {elapsed:.2f}s",
                    flush=True,
                )
    summary = {
        "engine": {name: importlib.metadata.version(name) for name in ("rapidocr", "onnxruntime")},
        "pages": len(selected),
        "regions": len(records),
        "records": records,
        "external_api_calls": 0,
        "elapsed_inference_seconds": round(sum(row["elapsed_seconds"] for row in records), 3),
        "limitations": [
            "Text detection and confidence do not establish table row/column correctness.",
            "This probe does not replace the visually checked structured supplements.",
            "Model weights may be downloaded; page images are processed locally.",
        ],
    }
    atomic_json(output / "results.json", summary)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch", type=Path, required=True)
    parser.add_argument("--pages", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    probe(args.batch, set(args.pages.split(",")), args.output)


if __name__ == "__main__":
    main()
