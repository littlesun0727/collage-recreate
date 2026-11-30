import io
import json
from concurrent.futures import Future
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import pytest
from PIL import Image

import pipeline as entry
from collage import output_cache
from collage.storage import read, save


@pytest.fixture
def scratch():
    with TemporaryDirectory() as folder:
        yield Path(folder)


def test_case_cache_preserves_customer_work_and_falls_back(scratch, monkeypatch):
    tmp_path = scratch
    case = tmp_path/"case"
    photos = case/"inputs/photos"
    photos.mkdir(parents=True)
    Image.new("RGB", (100, 100), "white").save(photos/"layout.png")
    cache = tmp_path/"cache"
    calls = []

    def ask(stage, context, *args):
        calls.append(stage)
        if stage == "classify":
            return {"materials": [{"id": context["ids"][0], "category": "person",
                                   "focus_point": [.5, .5], "cutout_ok": True}]}
        assert stage == "analyze"
        return {"background": {"type": "reference_clean", "id": "bg", "description": "paper"},
                "objects": [{"id": "p", "kind": "photo", "description": "portrait",
                             "bbox": [10, 40, 90, 80], "popout": [35, 25, 65, 75]},
                            {"id": "rim", "kind": "frame", "description": "border",
                             "photo_id": ["p"], "bbox": [8, 38, 92, 82]}], "layer_order": ["p", "rim"]}

    def clean(run, obj, size):
        calls.append("clean")
        return run/"prepared/reference.png"

    def extract(run, analysis, cleaned, compose):
        calls.append("extract")
        rim = Image.new("RGBA", (100, 100))
        rim.paste("blue", (8, 38, 92, 43))
        rim.save(run/"layer_001.png")
        bg = run/"layer_000.png"
        with Image.open(cleaned.result()) as image:
            image.save(bg)
        return {"bg": bg, "rim": run/"layer_001.png"}

    def mask(image, folder, ident):
        calls.append(("cutout", image.getpixel((0, 0))[:3]))
        folder.mkdir(exist_ok=True)
        alpha = Image.new("L", image.size)
        left = 10 if image.getpixel((0, 0))[0] else 30
        alpha.paste(255, (left, 15, 90, 95))
        alpha.save(folder/(ident+"-mask.png"))

    monkeypatch.setattr(entry.vlm, "ask", ask)
    monkeypatch.setattr(entry.pipeline.background, "clean", clean)
    monkeypatch.setattr(entry.pipeline.reveal, "extract", extract)
    monkeypatch.setattr(entry.pipeline.cutout, "subject", mask)

    def run(ident, color, **options):
        calls.clear()
        Image.new("RGB", (100, 100), color).save(photos/"person.png")
        save(case/"inputs/catalog.json", {"reference": "layout.png", "materials": {ident: "person.png"}})
        outputs = entry.run_case(case, **options)
        with ZipFile(outputs/"delivery.zip") as archive:
            return {name: archive.read(name) for name in archive.namelist()}

    first = run("materials_001", "red", cache_dir=cache)
    assert {"clean", "extract", "analyze", "classify"} <= set(calls)
    key = output_cache.reference_key(case/"artifacts/prepared/reference.png")
    template = cache/read(cache/"catalog_cache.json")[key]
    assert {p.name for p in template.iterdir()} == {"analysis.json", "scene.json", "delivery.zip"}

    hit = run("materials_002", "green", cache_dir=cache)
    assert calls == ["classify", ("cutout", (0, 128, 0))]
    assert "masks/materials_001.png" not in hit
    assert "masks/materials_002.png" in hit
    assert hit["masks/materials_002.png"] != first["masks/materials_001.png"]
    assert hit["layers/layer_001.png"] == first["layers/layer_001.png"]
    with Image.open(io.BytesIO(hit["layers/layer_001.png"])) as tile:
        assert tile.size == (84, 5)
    assert read(case/"outputs/scene.json") == json.loads(hit["scene.json"])
    assert hit == run("materials_002", "green")
    assert {"clean", "extract", "analyze"} <= set(calls)

    (template/"delivery.zip").write_bytes(b"broken")
    assert hit == run("materials_002", "green", cache_dir=cache)
    assert "analyze" not in calls and {"clean", "extract"} <= set(calls)

    assert hit == run("materials_002", "green", cache_dir=cache)
    assert calls == ["classify", ("cutout", (0, 128, 0))]
    template = cache/read(cache/"catalog_cache.json")[key]
    save(template/"analysis.json", {"invalid": True})
    assert hit == run("materials_002", "green", cache_dir=cache)
    assert {"analyze", "clean", "extract"} <= set(calls)

    Image.new("RGB", (100, 100), "black").save(photos/"layout.png")
    run("materials_002", "green", cache_dir=cache)
    assert "analyze" in calls
    assert len(read(cache/"catalog_cache.json")) == 2


def test_cached_scene_keeps_delivered_text_and_embedded_text(scratch):
    bg = {"id": "bg", "kind": "background", "background_type": "solid_color"}
    title = {"id": "title", "kind": "text", "text": "Birthday"}
    caption = {"id": "caption", "kind": "text", "text": "2026"}
    layout = {"reference_size": [30, 30], "objects": [bg, title, caption],
              "layer_order": ["bg", "title", "caption"]}
    files = {}
    for i, obj in enumerate((bg, title)):
        image = Image.new("RGBA", (30, 30), "white" if i == 0 else (0, 0, 0, 0))
        image.paste("black", (2, 2, 6, 8))
        files[obj["id"]] = scratch/f"layer_{i:03d}.png"
        image.save(files[obj["id"]])
    save(scratch/"lettering.json", {"title": {"action": "rendered"},
                                    "caption": {"action": "embedded", "owner": "bg"}})
    entry.pipeline.deliver(scratch, layout, [], [], files)
    cached = output_cache.read_layers(scratch, layout)
    assert cached.order == ["bg", "title"]
    dest = scratch/"next"
    dest.mkdir()
    catalog = Future()
    catalog.set_result([])
    entry.pipeline.assemble(dest, dest, layout, catalog, cached_layers=cached)
    assert read(dest/"scene.json") == read(scratch/"scene.json")
    with ZipFile(scratch/"delivery.zip") as first, ZipFile(dest/"delivery.zip") as second:
        assert first.namelist() == second.namelist()
        assert all(first.read(name) == second.read(name) for name in first.namelist())


@pytest.mark.parametrize("total,missing,reusable", [
    (0, 0, True), (2, 2, True), (15, 3, True), (7, 3, True),
    (6, 3, False), (3, 3, False), (11, 11, False),
])
def test_missing_decoration_threshold(scratch, total, missing, reusable):
    bg = {"id": "bg", "kind": "background", "background_type": "solid_color"}
    decor = [{"id": f"d{i}", "kind": "frame" if i % 2 else "overlay"} for i in range(total)]
    objects = [bg, *decor]
    layout = {"objects": objects, "layer_order": [o["id"] for o in objects], "reference_size": [8, 8]}
    files = {}
    for i, obj in enumerate(objects[:len(objects)-missing]):
        path = scratch/f"layer_{i:03d}.png"
        Image.new("RGBA", (8, 8), "red").save(path)
        files[obj["id"]] = path
    entry.pipeline.deliver(scratch, layout, [], [], files)
    layers = output_cache.read_layers(scratch, layout)
    assert (layers is not None) == reusable
    if reusable:
        assert layers.order == list(files)


@pytest.mark.parametrize("kind,fill,reusable", [
    ("solid_color", "#00000000", True), ("solid_color", "#abcdef00", True),
    ("solid_color", "#00000001", False), ("solid_color", "#ffffff", False),
    ("reference_clean", "#00000000", False), ("photo", "#00000000", False),
])
def test_omitted_background(scratch, kind, fill, reusable):
    bg = {"id": "bg", "kind": "background", "background_type": kind, "style": {"fill": fill}}
    photo = {"id": "p", "kind": "photo"}
    layout = {"objects": [bg, photo], "layer_order": ["bg", "p"], "reference_size": [8, 8]}
    scene = {"schema_version": "harmony-collage-scene-v2", "canvas_size": [8, 8],
             "layers": [{**photo, "source": {"type": "customer_asset", "asset_id": "m"}}]}
    save(scratch/"scene.json", scene)
    with ZipFile(scratch/"delivery.zip", "w") as archive:
        archive.write(scratch/"scene.json", "scene.json")
    cached = output_cache.read_layers(scratch, layout)
    assert (cached is not None) == reusable
    if reusable:
        assert cached.order == ["p"]
