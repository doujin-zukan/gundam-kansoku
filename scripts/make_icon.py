# ガンダム観測所アイコン生成（承認済み原画：ミオリネ A案・赤背景）
import base64, io, os
from PIL import Image

SRC = os.path.join(os.path.dirname(__file__), "..", "icon-ai",
                   "media-generation-miorine-v3-a-red-0-e91d1ac9-6e15-4def-bc61-f6f71121c9b5.webp")
OUT = os.path.join(os.path.dirname(__file__), "..", "assets", "icon")
os.makedirs(OUT, exist_ok=True)

im = Image.open(SRC).convert("RGB")
w, h = im.size
s = min(w, h)
im = im.crop(((w - s) // 2, (h - s) // 2, (w + s) // 2, (h + s) // 2))

def save_b64(img, name, fmt="PNG"):
    buf = io.BytesIO()
    img.save(buf, fmt)
    with open(os.path.join(OUT, name + ".b64"), "w") as f:
        f.write(base64.b64encode(buf.getvalue()).decode())

save_b64(im.resize((512, 512), Image.LANCZOS), "icon-512.png")
save_b64(im.resize((192, 192), Image.LANCZOS), "icon-192.png")
save_b64(im.resize((180, 180), Image.LANCZOS), "apple-touch-icon.png")
save_b64(im.resize((64, 64), Image.LANCZOS), "favicon.png")
# maskable: 80%に縮小して背景色（左上ピクセル）で余白を埋める
bg = im.getpixel((5, 5))
canvas = Image.new("RGB", (512, 512), bg)
inner = im.resize((410, 410), Image.LANCZOS)
canvas.paste(inner, (51, 51))
save_b64(canvas, "icon-maskable-512.png")
# favicon.ico
buf = io.BytesIO()
im.resize((64, 64), Image.LANCZOS).save(buf, "ICO")
with open(os.path.join(OUT, "favicon.ico.b64"), "w") as f:
    f.write(base64.b64encode(buf.getvalue()).decode())
print("icons written:", sorted(os.listdir(OUT)))
