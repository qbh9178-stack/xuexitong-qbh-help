"""Generate the app icon (run with a Python that has Pillow)."""

from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).resolve().parent
SIZE = 256
img = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))

# Blue gradient background with a rounded mask.
grad = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
gd = ImageDraw.Draw(grad)
for y in range(SIZE):
    t = y / (SIZE - 1)
    r = int(37 + (29 - 37) * t)
    g = int(99 + (78 - 99) * t)
    b = int(235 + (216 - 235) * t)
    gd.line([(0, y), (SIZE, y)], fill=(r, g, b, 255))
mask = Image.new("L", (SIZE, SIZE), 0)
ImageDraw.Draw(mask).rounded_rectangle((6, 6, SIZE - 7, SIZE - 7), radius=58, fill=255)
img.paste(grad, (0, 0), mask)

# White "学" centred in the tile.
draw = ImageDraw.Draw(img)
font_path = Path(r"C:\Windows\Fonts\msyhbd.ttc")
font = ImageFont.truetype(str(font_path), 126) if font_path.exists() else ImageFont.load_default()
bbox = draw.textbbox((0, 0), "学", font=font)
w, h = bbox[2] - bbox[0], bbox[3] - bbox[1]
draw.text(((SIZE - w) / 2 - bbox[0], (SIZE - h) / 2 - bbox[1] - 8), "学", font=font, fill="white")

# Small green check badge.
draw.ellipse((154, 154, 246, 246), fill=(34, 197, 94, 255), outline=(255, 255, 255, 255), width=6)
draw.line([(179, 201), (197, 220), (225, 181)], fill="white", width=13, joint="curve")

img.save(HERE / "app.ico", format="ICO", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
img.save(HERE / "app-icon.png", format="PNG")
print("saved", HERE / "app.ico")
