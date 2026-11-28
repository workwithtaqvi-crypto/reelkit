"""CI smoke test: drive the built exe like a user would and make sure a video comes out."""
import pathlib
import subprocess
import sys

from PIL import Image, ImageDraw

exe = pathlib.Path(sys.argv[1]).resolve()
base = exe.parent
subprocess.check_call([str(exe), "new", "ci", "--url", "https://example.com", "--title", "Example",
                       "--hook", "SMOKE TEST", "--part", "1"])
assets = base / "projects" / "ci" / "assets"
img = Image.new("RGB", (1080, 1778), (20, 30, 60))
ImageDraw.Draw(img).rectangle((60, 200, 1020, 600), fill=(255, 106, 61))
img.save(assets / "homepage.png")
Image.new("RGB", (1080, 5000), (30, 40, 70)).save(assets / "content.png")
subprocess.check_call([str(exe), "build", "ci", "--draft"])
out = base / "projects" / "ci" / "draft.mp4"
assert out.exists() and out.stat().st_size > 10000, "no video produced"
print("SMOKE TEST OK", out.stat().st_size, "bytes")
