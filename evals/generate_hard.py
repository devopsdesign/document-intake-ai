"""Draw the 24 difficult documents in evals/hard/ and their answer key.

    pip install opencv-python-headless pillow
    python evals/generate_hard.py

Same made-up businesses as generate.py, photographed badly: four documents each
of handwriting, crumpled paper, dark photo, steep angle and faded ink, plus four
with several problems at once. Every value can still be read by a careful person.
"""

import json
import random

import cv2
import numpy as np
from generate import HERE, build, draw
from PIL import Image, ImageDraw, ImageFont

OUT = HERE / "hard"
HANDS = (("Caveat", 40), ("PatrickHand", 33), ("ReenieBeanie", 46))
KINDS = ("receipt", "quote", "work_order", "receipt")


def handwritten(doc, rng):
    """A printed pad filled in by hand, the usual 'nota' of a small shop."""
    name, size = HANDS[doc["style"] % len(HANDS)]
    hand = ImageFont.truetype(str(HERE / "fonts" / f"{name}.ttf"), size)
    printed = ImageFont.truetype("DejaVuSans.ttf", 19)
    title = ImageFont.truetype("DejaVuSerif-Bold.ttf", 27)
    image = Image.new("RGB", (760, 900), (250, 248, 240))
    pen = ImageDraw.Draw(image)

    def write(x, y, text, anchor="ls"):
        # Uneven baseline, like a real hand.
        pen.text((x + rng.randint(-4, 4), y + rng.randint(-4, 4)), text, font=hand, fill=(30, 45, 130), anchor=anchor)

    pen.text((50, 40), doc["shop"], font=title, fill=(120, 30, 30))
    pen.text((50, 82), doc["title"], font=printed, fill=(120, 30, 30))
    pen.text((430, 82), "Fecha:", font=printed, fill=(120, 30, 30))
    year, month, day = doc["expected"]["date"].split("-")
    write(505, 102, f"{int(day)}/{int(month)}/{year[2:]}")
    y = 175
    for quantity, item, price in doc["lines"]:
        pen.line((50, y + 8, 710, y + 8), fill=(200, 170, 170))
        write(55, y, f"{quantity}  {item}")
        write(705, y, f"{quantity * price:,.2f}", "rs")
        y += 58
    rows = [("Subtotal", doc["subtotal"]), ("IVA", doc["tax"]), ("TOTAL $ M.N.", doc["total"])]
    for label, value in rows:
        if value is not None:
            pen.text((400, y - 20), label, font=printed, fill=(120, 30, 30))
            write(705, y, f"{value:,.2f}", "rs")
            y += 52
    return image.crop((0, 0, 760, y + 10))


def crumple(photo, noise):
    """Random folds: each one bends the paper a little and changes its shade."""
    h, w = photo.shape[:2]
    ys, xs = np.mgrid[0:h, 0:w].astype(np.float32)
    height = np.zeros((h, w), np.float32)
    for _ in range(16):
        angle = noise.uniform(0, np.pi)
        distance = (xs - noise.uniform(0, w)) * np.cos(angle) + (ys - noise.uniform(0, h)) * np.sin(angle)
        height += noise.uniform(-1, 1) * np.abs(distance) / 100
    dy, dx = np.gradient(cv2.GaussianBlur(height, (0, 0), 2))
    bent = cv2.remap(photo, xs + dx * 130, ys + dy * 130, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
    shade = 1 + np.clip((dx + dy) * 4.5, -0.45, 0.15)
    return np.clip(bent * shade[..., None], 0, 255).astype(np.uint8)


def darken(photo, noise):
    """Night-time phone photo: dim, one lit corner, grainy."""
    h, w = photo.shape[:2]
    ys, xs = np.mgrid[0:h, 0:w].astype(np.float32)
    light = 0.12 + 0.33 * np.exp(-(((xs / w - noise.uniform(0.2, 0.8)) ** 2) + (ys / h - 0.3) ** 2) * 2.5)
    warm = np.array([0.75, 0.9, 1.0], np.float32)  # BGR
    return np.clip(photo * light[..., None] * warm + noise.normal(0, 7, photo.shape), 0, 255).astype(np.uint8)


def tilt(photo, noise):
    """Taken from the side, on a table, with a little hand shake."""
    h, w = photo.shape[:2]
    table = np.full((h + 160, w + 160, 3), (62, 84, 110), np.uint8)
    corners = np.float32([[0, 0], [w, 0], [w, h], [0, h]])
    side = noise.choice([-1, 1])
    lean, rise = 0.17 * w, 0.13 * h
    left, right = (0, rise) if side > 0 else (rise, 0)
    seen = np.float32([[lean, left], [w - 20, right], [w, h - right], [0, h - left]]) + 80
    seen += np.float32(noise.uniform(-15, 15, seen.shape))
    warp = cv2.getPerspectiveTransform(corners, seen)
    out = cv2.warpPerspective(photo, warp, (w + 160, h + 160), table, cv2.INTER_AREA, cv2.BORDER_TRANSPARENT)
    return cv2.blur(out, (4, 1))


def fade(photo, noise):
    """Old thermal paper: pale ink with vertical bands that nearly vanish."""
    bands = cv2.GaussianBlur(noise.uniform(0.16, 0.42, (1, photo.shape[1], 1)).astype(np.float32), (0, 0), 9)
    paper = np.array([205, 226, 232], np.float32)
    ink = 1 - photo.astype(np.float32) / 255
    bands = bands.reshape(1, -1, 1)
    return np.clip(paper * (1 - ink * bands) + noise.normal(0, 3, photo.shape), 0, 255).astype(np.uint8)


def main():
    rng, noise = random.Random(77), np.random.default_rng(77)
    OUT.mkdir(exist_ok=True)
    recipes = [
        ("handwritten", True, ()),
        ("crumpled", False, (crumple,)),
        ("dark", False, (darken,)),
        ("angled", False, (tilt,)),
        ("faded", False, (fade,)),
        ("combined", True, (crumple, tilt, darken)),
    ]
    key = {}
    for group, by_hand, effects in recipes:
        for i, kind in enumerate(KINDS):
            doc = build(rng, f"{group}-{i + 1}", kind, i, with_tax=i != 3)
            page = handwritten(doc, rng) if by_hand else draw(doc, rng).convert("RGB")
            photo = cv2.cvtColor(np.asarray(page), cv2.COLOR_RGB2BGR)
            for effect in effects:
                photo = effect(photo, noise)
            file = f"{doc['name']}.jpg"
            cv2.imwrite(str(OUT / file), photo, [cv2.IMWRITE_JPEG_QUALITY, 72])
            key[file] = {"expect": "accept", "fields": doc["expected"], "extra": doc["extra"]}
    (HERE / "hard-answers.json").write_text(json.dumps(key, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{len(key)} documents")


if __name__ == "__main__":
    main()
