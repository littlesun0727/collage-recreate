from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from PIL import Image

from collage.pipeline import oriented_photo, save_material_preview


@pytest.mark.parametrize("mode", ["RGBA", "P", "RGB"])
def test_png_transparency_is_white_only_in_preview(mode):
    with TemporaryDirectory() as folder:
        src = Path(folder)/"input.png"
        dst = Path(folder)/"preview.jpg"
        if mode == "RGBA":
            im = Image.new(mode, (72, 32), (255, 0, 0, 0))
            im.paste((0, 0, 0, 128), (48, 0, 72, 32))
        elif mode == "P":
            im = Image.new(mode, (72, 32), 0)
            im.putpalette([255, 0, 0, 0, 0, 0] + [0]*762)
            im.info["transparency"] = 0
        else:
            im = Image.new(mode, (72, 32), (255, 0, 0))
            im.info["transparency"] = (255, 0, 0)
        im.paste(1 if mode == "P" else "black", (24, 0, 48, 32))
        im.save(src)
        assert save_material_preview(src, dst) == ([72, 32], (72, 32))
        with Image.open(dst) as jpg, oriented_photo(src) as original:
            assert jpg.mode == "RGB"
            assert min(jpg.getpixel((12, 16))) >= 250
            assert max(jpg.getpixel((36, 16))) <= 5
            if mode == "RGBA":
                assert 120 <= jpg.getpixel((60, 16))[0] <= 134
            assert original.getpixel((12, 16))[3] == 0


def test_jpeg_preview_preserves_full_oriented_dimensions():
    with TemporaryDirectory() as folder:
        src = Path(folder)/"input.jpg"
        dst = Path(folder)/"preview.jpg"
        im = Image.new("RGB", (4096, 2048), "white")
        im.paste("black", (0, 0, 2048, 2048))
        exif = Image.Exif()
        exif[274] = 6
        im.save(src, exif=exif)
        assert save_material_preview(src, dst) == ([2048, 4096], (512, 1024))
        with Image.open(dst) as jpg:
            assert max(jpg.getpixel((256, 256))) <= 5
            assert min(jpg.getpixel((256, 768))) >= 250
