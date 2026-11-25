"""Generate real-format demo inputs (PNG, JPG, text PDF) from the fixture transcriptions.

The output is deterministic: the same arguments always give the same bytes, so a degraded scan
that once fooled one OCR read can be reproduced exactly. Rendering needs Pillow.

    python -m duco.synthetic inputs                 # clean PNG, JPG, text PDF and transcript
    python -m duco.synthetic inputs_noisy --noisy   # the same documents, degraded

These are printed text, not handwriting. Handwriting is not generated and is not verified.
"""

import argparse
import json
import random
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"
SOURCES = {
    "priya_pt_invoice.png": "priya_pt_invoice.png.txt",
    "surgeon_estimate.jpg": "surgeon_estimate.jpg.txt",
    "aarav_mri_report.pdf": "aarav_mri_report.pdf.txt",
    "user_query.txt": "user_query.txt",
}
FONT_FILES = (Path(r"C:\Windows\Fonts\arial.ttf"), Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"))

# (blur radius, noise amplitude 0-1, scale, contrast 0-1, rotation degrees). Chosen from a sweep,
# not by hand: at these settings some OCR reads of a scan come out wrong while others stay right.
MILD = {"blur": 1.0, "noise": 0.10, "scale": 0.8, "contrast": 0.9, "angle": 1.0}
MODERATE = {"blur": 1.2, "noise": 0.20, "scale": 0.6, "contrast": 0.8, "angle": 1.5}
SEVERE = {"blur": 3.0, "noise": 0.60, "scale": 0.4, "contrast": 0.45, "angle": 5.0}


def _font(size):
    from PIL import ImageFont

    for path in FONT_FILES:
        if path.is_file():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default(size)


def render_text_image(text: str, size: int = 30):
    """Printed text on a white page, as a grayscale Pillow image."""
    from PIL import Image, ImageDraw

    lines = text.strip("\n").splitlines() or [""]
    font = _font(size)
    width = max(int(font.getlength(line)) for line in lines) + 80
    image = Image.new("L", (width, (size + 14) * len(lines) + 70), 255)
    draw = ImageDraw.Draw(image)
    for index, line in enumerate(lines):
        draw.text((40, 35 + index * (size + 14)), line, font=font, fill=0)
    return image


def degrade(image, seed: int, blur: float, noise: float, scale: float, contrast: float, angle: float):
    """A deterministic worse copy: rotated, shrunk, blurred, faded and noisy, like a poor scan."""
    from PIL import Image, ImageChops, ImageFilter

    image = image.rotate(angle, expand=True, fillcolor=255, resample=Image.BICUBIC)
    image = image.resize((max(1, int(image.width * scale)), max(1, int(image.height * scale))), Image.BILINEAR)
    image = image.filter(ImageFilter.GaussianBlur(blur))
    image = image.point(lambda value: 255 - int((255 - value) * contrast))
    random_noise = Image.frombytes("L", image.size, random.Random(seed).randbytes(image.width * image.height))
    random_noise = random_noise.point(lambda value: 128 + int((value - 128) * noise))
    return ImageChops.add(image, random_noise, 1.0, -128)


def text_pdf(lines) -> bytes:
    """A one-page PDF with real, selectable text (so no OCR is needed to read it)."""
    def escape(line):
        return line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    body = "BT /F1 12 Tf 14 TL 72 720 Td\n" + "\n".join(f"({escape(line)}) Tj T*" for line in lines) + "\nET"
    stream = body.encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offsets = b"%PDF-1.4\n", []
    for number, content in enumerate(objects, 1):
        offsets.append(len(out))
        out += str(number).encode() + b" 0 obj\n" + content + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 " + str(len(objects) + 1).encode() + b"\n0000000000 65535 f \n"
    out += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    out += b"trailer\n<< /Size " + str(len(objects) + 1).encode() + b" /Root 1 0 R >>\nstartxref\n"
    return out + str(xref).encode() + b"\n%%EOF"


def write_inputs(directory, degraded: dict | None = None, seed: int = 1, size: int = 30, *, note_template=False) -> list:
    """Write the four inputs in their real formats. `degraded` (a dict of degrade settings) applies to the images."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    layout = directory / "priya_pt_invoice.note.json"
    if note_template and degraded:
        raise ValueError("Generate the aligned note template without image degradation.")
    if layout.exists() and not note_template:
        raise ValueError("Use a fresh directory for inputs without a billing-note layout.")
    written = []
    for name, source in SOURCES.items():
        text = (FIXTURES / source).read_text(encoding="utf-8")
        target = directory / name
        if name.endswith(".txt"):
            target.write_text(text, encoding="utf-8")
        elif name.endswith(".pdf"):
            target.write_bytes(text_pdf(text.splitlines()))
        else:
            if note_template and name == "priya_pt_invoice.png":
                from PIL import Image, ImageDraw

                body = "\n".join(line for line in text.splitlines() if not line.startswith("Billing note:"))
                header = render_text_image(body + "\nBilling note (write below):", size)
                image = Image.new("L", (header.width, header.height + 150), 255)
                image.paste(header)
                box = [40, header.height, image.width - 40, image.height - 25]
                ImageDraw.Draw(image).rectangle((box[0]-1, box[1]-1, box[2], box[3]), outline=0)
                layout.write_text(json.dumps({"image_size": list(image.size), "box": box}), encoding="utf-8")
            else:
                image = render_text_image(text, size)
            if degraded:
                image = degrade(image, seed=seed, **degraded)
            image.save(target, **({"quality": 92} if name.endswith(".jpg") else {}))
        written.append(target)
    return written


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("directory", type=Path)
    parser.add_argument("--noisy", action="store_true", help="degrade the images like a poor scan")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--note-template", action="store_true", help="include an empty billing-note box and crop coordinates")
    args = parser.parse_args()
    for path in write_inputs(args.directory, MODERATE if args.noisy else None, args.seed, note_template=args.note_template):
        print(path)


if __name__ == "__main__":
    main()
