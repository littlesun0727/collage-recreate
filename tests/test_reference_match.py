from pathlib import Path
from tempfile import TemporaryDirectory

import cv2 as cv
import numpy as np
from PIL import Image

import pipeline as entry
from collage import output_cache, reference_match
from collage.storage import read, save


def test_reference_variants_use_correct_canvas_and_promote_detail(monkeypatch):
    rng = np.random.default_rng(73)
    broad = cv.resize(rng.integers(0, 220, (20, 25, 3), dtype=np.uint8), (600, 480),
                      interpolation=cv.INTER_CUBIC).astype("int16")
    fine = rng.integers(-16, 17, (480, 600, 1), dtype=np.int16)
    original = Image.fromarray(np.clip(broad+fine, 0, 255).astype("uint8")).convert("RGBA")
    low = original.resize((300, 240), Image.Resampling.LANCZOS)
    calls = []

    def ask(stage, ctx, *args):
        calls.append(stage)
        assert stage == "analyze"
        return {"background": {"id": "bg", "type": "reference_clean", "description": "paper"},
                "objects": [], "layer_order": []}

    def clean(run, obj, size):
        calls.append("clean")
        return run/"prepared/reference.png"

    monkeypatch.setattr(entry.vlm, "ask", ask)
    monkeypatch.setattr(entry.pipeline.background, "clean", clean)
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        case, cache = root/"case", root/"cache"
        photos = case/"inputs/photos"
        photos.mkdir(parents=True)

        def run(image, filename="r.png"):
            calls.clear()
            save(case/"inputs/catalog.json", {"reference": filename, "materials": {}})
            image.save(photos/filename)
            dest = entry.run_case(case, cache_dir=cache)
            return read(dest/"scene.json")

        run(low)
        assert calls == ["analyze", "clean"]
        low_key = output_cache.reference_key(case/"artifacts/prepared/reference.png")
        old_folder = cache/read(cache/"catalog_cache.json")[low_key]
        for ratio in (.73, .66, .87):
            scene = run(low.resize((round(300*ratio), round(240*ratio)), Image.Resampling.LANCZOS))
            assert scene["canvas_size"] == [300, 240] and not calls
        scene = run(low.crop((3, 0, 300, 240)))
        assert not calls
        assert abs(scene["canvas_size"][0]-297) <= 1
        assert scene["layers"][0]["source"]["size"] == scene["canvas_size"]
        assert run(low.resize(original.size, Image.Resampling.BICUBIC))["canvas_size"] == [300, 240]
        assert not calls
        with monkeypatch.context() as direct:
            def unexpected(*args):
                raise AssertionError("Cache hit should skip detail sampling, cleaning and Reveal")

            direct.setattr(reference_match, "higher_detail", unexpected)
            direct.setattr(entry.pipeline.reveal, "extract", unexpected)
            direct.setattr(entry.pipeline.background, "clean", unexpected)
            assert run(original)["canvas_size"] == [300, 240] and not calls
            assert run(original.convert("RGB"), "r.jpeg")["canvas_size"] == [300, 240] and not calls
            assert read(cache/"catalog_cache.json") == {low_key: old_folder.name}

        monkeypatch.setattr(output_cache, "UPGRADE_HIGHER_DETAIL", True)
        assert run(original)["canvas_size"] == [600, 480]
        assert calls == ["clean"]
        high_key = output_cache.reference_key(case/"artifacts/prepared/reference.png")
        entries = read(cache/"catalog_cache.json")
        assert set(entries) == {high_key} and not old_folder.exists()
        assert len(list(cache.glob("*/delivery.zip"))) == 1
        assert reference_match.known(cache, low_key) is None
        assert run(low)["canvas_size"] == [600, 480] and not calls

        # Legacy entries without the sidecar still work and can acquire a fingerprint.
        (cache/reference_match.DATABASE).unlink()
        assert run(original)["canvas_size"] == [600, 480] and not calls
        assert (cache/reference_match.DATABASE).is_file()
        (cache/reference_match.DATABASE).unlink()
        assert output_cache.index_history(cache, case) == (1, 0, 0)
        assert output_cache.index_history(cache, case) == (0, 1, 0)
        edited = low.copy()
        edited.paste("white", (42, 80, 96, 98))
        run(edited)
        assert calls == ["analyze", "clean"]
        assert "匹配总耗时" in (case/"artifacts/pipeline.log").read_text(encoding="utf-8")


def test_geometry_mapping_keeps_relative_points():
    from collage.layout.analysis import compile_inventory
    wire = {"background": {"type": "solid_color", "color": "#ffffff"},
            "objects": [{"id": "p", "kind": "photo", "description": "portrait",
                         "bbox": [10,40,90,80], "popout": [35,25,65,75]},
                        {"id":"rim","kind":"frame","description":"border","photo_id":["p"],
                         "bbox":[8,38,92,82]}],"layer_order":["p","rim"]}
    layout = compile_inventory(wire, [100, 100], "pixel")
    updated = output_cache.remap_analysis(layout, (1, 0, 100, 100), (198, 200))
    for old, new in zip(layout["objects"], updated["objects"]):
        for key in ("bbox", "popout_bbox", "window_bbox"):
            if key in old:
                l,t,r,b = old[key]
                assert new[key] == [2*max(0,l-1), 2*t, 2*(r-1), 2*b]


def test_ambiguous_matches_and_changed_small_title():
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        rng = np.random.default_rng(9)
        rgb = cv.resize(rng.integers(60, 210, (24, 24, 3), dtype="uint8"), (1200, 1200))
        original = Image.fromarray(rgb).convert("RGBA")
        box = (400, 470, 450, 495)
        original.paste("black", box)
        path = root/"q.png"
        original.save(path)
        entries = {}
        for key in ("template1", "template2"):
            entries[key] = key
            save(root/key/"analysis.json", {"objects":[{"id":"t","kind":"text","text":"title","bbox":box}]})
            reference_match.record(root, key, key, path, original.size)
        assert reference_match.find(root, entries, path, original.size) is None
        original.paste("white", (414, 475, 427, 488))
        original.save(path)
        assert reference_match.find(root, {"template1":"template1"}, path, original.size) is None
