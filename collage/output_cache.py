"""Optional reuse of completed case outputs. Cache errors are local misses."""
import hashlib
import io
import json
import re
import shutil
import struct
import tempfile
from copy import deepcopy
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from time import perf_counter
from uuid import uuid4
from zipfile import ZipFile

from filelock import FileLock
from jsonschema import Draft202012Validator
from PIL import Image, ImageColor

from . import contracts
from . import reference_match
from .object_roles import is_customer_photo
from .storage import read, save
from .timings import log


# Temporarily prefer the verified fixed layers even when the input has more detail.
UPGRADE_HIGHER_DETAIL = False


@dataclass
class CachedLayers:
    order: list
    sources: dict
    tiles: dict
    lettering: dict


def reference_key(path):
    with Image.open(path) as image:
        digest = hashlib.sha256(struct.pack(">II", *image.size))
        for top in range(0, image.height, 128):
            digest.update(image.crop((0, top, image.width, min(top + 128, image.height))).convert("RGBA").tobytes())
    return digest.hexdigest()


def read_layers(folder, analysis):
    objects = {obj["id"]: obj for obj in analysis["objects"]}
    scene = read(folder/"scene.json")
    size = analysis["reference_size"]
    order = [layer["id"] for layer in scene["layers"]]
    delivered = set(order)
    required = {oid for oid, obj in objects.items() if obj["kind"] not in ("text", "frame", "overlay")}
    bg_id = analysis["layer_order"][0]
    bg = objects[bg_id]
    if bg_id not in delivered and bg.get("background_type") == "solid_color":
        fill = bg.get("style", {}).get("fill")
        if fill and ImageColor.getcolor(fill, "RGBA")[3] == 0:
            required.discard(bg_id)
    if (scene["schema_version"] != "harmony-collage-scene-v2" or scene["canvas_size"] != size
            or len(order) != len(delivered) or not required <= delivered <= objects.keys()
            or (bg_id in delivered and order[0] != bg_id)):
        return None
    expected_decor = {oid for oid, obj in objects.items()
                      if obj["kind"] in ("frame", "overlay") and not obj.get("linked_to")}
    missing = expected_decor - delivered
    if len(missing) >= 3 and 2 * len(missing) >= len(expected_decor):
        log(f"缓存固定装饰缺少 {len(missing)}/{len(expected_decor)} 层，重新拆层")
        return None
    positions = {oid: i for i, oid in enumerate(order)}
    cached = CachedLayers(order, {}, {}, {})
    with ZipFile(folder/"delivery.zip") as archive:
        if scene != json.loads(archive.read("scene.json")):
            raise ValueError("scene.json differs from delivery.zip")
        for layer in scene["layers"]:
            oid = layer["id"]
            obj = objects[oid]
            source = layer["source"]
            fields = {k: v for k, v in layer.items() if k not in ("source", "lettering")}
            # deliver() drops this hint when the referenced frame is absent or below the photo.
            if "popout_above" in obj and positions.get(obj["popout_above"], -1) <= positions[oid]:
                obj = {k: v for k, v in obj.items() if k != "popout_above"}
            if fields != obj:
                return None
            if is_customer_photo(obj):
                if source["type"] != "customer_asset":
                    return None
                continue
            name = source["file"]
            if (source["type"] != "png" or source["placement"] != "tile"
                    or not re.fullmatch(r"layers/layer_[0-9]+\.png", name) or name in cached.tiles):
                return None
            data = archive.read(name)
            x, y = source["offset"]
            w, h = source["size"]
            if any(type(n) is not int for n in (x, y, w, h)) or not (0 <= x < x+w <= size[0] and 0 <= y < y+h <= size[1]):
                return None
            with Image.open(io.BytesIO(data), formats=("PNG",)) as image:
                if image.size != (w, h) or image.mode != "RGBA":
                    return None
                image.verify()
            cached.sources[oid] = source
            cached.tiles[name] = data
            if "lettering" in layer:
                cached.lettering[oid] = layer["lettering"]
    return cached


@lru_cache(maxsize=8)
def _load_catalog(path, stamp):
    return read(path)


def catalog(root):
    try:
        path = root/"catalog_cache.json"
        stat = path.stat()
    except FileNotFoundError:
        return {}
    return _load_catalog(path, (stat.st_mtime_ns, stat.st_ino, stat.st_size))


def lookup_outputs(root, key, size):
    try:
        name = catalog(root).get(key)
        if not isinstance(name, str) or Path(name).name != name or name in ("", ".", ".."):
            return None, None
        folder = (root/name).resolve()
        if folder.parent != root:
            return None, None
        analysis = read(folder/"analysis.json")
        Draft202012Validator(contracts.ANALYSIS).validate(analysis)
        ids = [obj["id"] for obj in analysis["objects"]]
        order = analysis["layer_order"]
        if (analysis["reference_size"] != size or not order or len(set(ids)) != len(ids)
                or sorted(ids) != sorted(order)
                or [o["id"] for o in analysis["objects"] if o["kind"] == "background"] != [order[0]]):
            return None, None
    except Exception as exc:
        log(f"缓存 analysis 不可用：{type(exc).__name__}")
        return None, None
    try:
        return analysis, read_layers(folder, analysis)
    except Exception as exc:
        log(f"缓存固定层不可用：{type(exc).__name__}")
        return analysis, None


def remap_analysis(analysis, box, size):
    left, top, right, bottom = box
    sx, sy = size[0]/(right-left), size[1]/(bottom-top)
    factor = (sx+sy)/2
    updated = deepcopy(analysis)
    updated["reference_size"] = list(size)
    for obj in updated["objects"]:
        for field in ("bbox", "window_bbox", "popout_bbox"):
            if field not in obj:
                continue
            l, t, r, b = obj[field]
            bounds = [round((max(l,left)-left)*sx), round((max(t,top)-top)*sy),
                      round((min(r,right)-left)*sx), round((min(b,bottom)-top)*sy)]
            if bounds[2] <= bounds[0] or bounds[3] <= bounds[1]:
                raise ValueError(f"裁切完全移除了 {obj['id']} 的 {field}")
            obj[field] = bounds
        style = obj.get("style", {})
        for field in ("font_size", "stroke_width", "outline_width"):
            if field in style:
                style[field] *= factor
        if "shadow" in style:
            shadow = style["shadow"]
            if "blur" in shadow:
                shadow["blur"] *= factor
            if "offset" in shadow:
                shadow["offset"] = [n*s for n,s in zip(shadow["offset"], (sx,sy))]
        if "card" in style:
            card = style["card"]
            if "radius" in card:
                card["radius"] *= factor
            if "padding" in card:
                card["padding"] = [n*factor for n in card["padding"]]
    Draft202012Validator(contracts.ANALYSIS).validate(updated)
    return updated


def crop_tiles(layers, box):
    # Use native template pixels. Only PNGs intersecting the crop boundary need re-encoding.
    left, top, right, bottom = box
    for source in layers.sources.values():
        x, y = source["offset"]
        w, h = source["size"]
        l, t, r, b = max(x,left), max(y,top), min(x+w,right), min(y+h,bottom)
        if r <= l or b <= t:
            raise ValueError("裁切完全移除了已交付图层")
        source["offset"] = [l-left, t-top]
        if (l,t,r,b) != (x,y,x+w,y+h):
            name = source["file"]
            stream = io.BytesIO()
            with Image.open(io.BytesIO(layers.tiles[name])) as image:
                image.crop((l-x,t-y,r-x,b-y)).save(stream, format="PNG")
            layers.tiles[name] = stream.getvalue()
            source["size"] = [r-l, b-t]


def lookup_reference(root, key, size, path):
    entries = catalog(root)
    if key in entries:
        layout, layers = lookup_outputs(root, key, size)
        if layers is not None:
            try:
                row = reference_match.known(root, key)
                if row and row[0] == entries[key] and row[1] and entries.get(row[1]) == row[2]:
                    better, fixed = lookup_outputs(root, row[1], list(row[3:]))
                    if fixed is not None:
                        log(f"精确命中，选用已升级的高清模板 {row[1][:12]}")
                        return better, fixed, None
                if not row or row[0] != entries[key]:
                    reference_match.record(root, key, entries[key], path, size)
                    log("历史模板已补登记相似指纹")
            except Exception as exc:
                log(f"相似索引不可用，保留精确命中：{type(exc).__name__}")
        log(f"精确匹配 {key[:12]}，analysis={layout is not None}，固定层={layers is not None}")
        return layout, layers, None
    started = perf_counter()
    match = reference_match.find(root, entries, path, size)
    log(f"本地相似检索与图像核对耗时 {(perf_counter()-started)*1000:.0f} ms")
    if match is None:
        log("精确及相似匹配未命中，走原解析")
        return None, None, None
    layout, layers = lookup_outputs(root, match.key, list(match.size))
    if layout is None:
        log("候选 analysis 无效，走原解析")
        return None, None, None
    left, top, right, bottom = match.box
    visible = (right-left, bottom-top)
    full_frame = match.box == (0, 0, *match.size)
    upgrade = UPGRADE_HIGHER_DETAIL and reference_match.higher_detail(root, path, size, match)
    log(f"相似命中 {match.key[:12]}，模板 {match.size}，裁切 {match.box}，本次 {size}，细节升级={upgrade}")
    if upgrade or layers is None:
        log("复用版式理解，基于本次参考图重建固定层")
        return remap_analysis(layout, match.box, size), None, match.key if upgrade and full_frame else None
    if not full_frame:
        layout = remap_analysis(layout, match.box, visible)
        crop_tiles(layers, match.box)
    log(f"复用固定层，交付画布 {layout['reference_size']}")
    return layout, layers, None


def publish_outputs(root, key, outputs, reference=None, replaces=None):
    root.mkdir(parents=True, exist_ok=True)
    index = root/"catalog_cache.json"
    with tempfile.TemporaryDirectory(dir=root) as scratch:
        staged = Path(scratch)/"outputs"
        staged.mkdir()
        for name in ("analysis.json", "scene.json", "delivery.zip"):
            shutil.copyfile(outputs/name, staged/name)
        with FileLock(str(index) + ".lock", timeout=5):
            entries = read(index) if index.exists() else {}
            if replaces and replaces not in entries:
                log("原模板已被另一任务升级，保留已发布的高清包")
                return False
            old_name = entries.get(replaces or key)
            name = uuid4().hex
            staged.rename(root/name)
            try:
                if reference is not None:
                    with Image.open(reference) as image:
                        size = image.size
                    reference_match.record(root, key, name, reference, size)
                if replaces:
                    del entries[replaces]
                entries[key] = name
                save(index, entries, indent=2)
            except Exception:
                shutil.rmtree(root/name)
                raise
            if old_name and old_name not in entries.values():
                retire_snapshot(root, old_name)
                reference_match.retire_folder(root, old_name)
            return True


def retire_snapshot(root, name):
    folder = root/name
    if Path(name).name != name or folder.resolve() != root.resolve()/name or not folder.is_dir():
        return
    files = list(folder.iterdir())
    if {p.name for p in files} != {"analysis.json", "scene.json", "delivery.zip"}:
        return
    try:
        for p in files:
            p.unlink()
        folder.rmdir()
    except OSError as exc:
        log(f"高清包已发布，旧包清理未完成：{exc}")


def index_history(root, history):
    """Attach original-reference fingerprints to already registered output snapshots."""
    entries = catalog(root)
    added = existing = unregistered = 0
    for path in history.rglob("artifacts/prepared/reference.png"):
        key = reference_key(path)
        if key not in entries:
            unregistered += 1
            continue
        with FileLock(str(root/"catalog_cache.json") + ".lock", timeout=5):
            name = catalog(root).get(key)
            if not isinstance(name, str) or (root/name).resolve().parent != root:
                raise ValueError(f"无效的历史缓存目录：{key}")
            row = reference_match.known(root, key)
            if row and row[0] == name:
                existing += 1
                continue
            with Image.open(path) as im:
                size = im.size
            layout = read(root/name/"analysis.json")
            if layout["reference_size"] != list(size):
                raise ValueError(f"历史参考图和缓存画布尺寸不符：{key}")
            reference_match.record(root, key, name, path, size)
            added += 1
    return added, existing, unregistered


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="为已登记的历史输出补建本地参考图相似索引")
    parser.add_argument("--cache-dir", type=Path, required=True)
    parser.add_argument("--history-dir", type=Path, required=True)
    args = parser.parse_args()
    added, existing, unregistered = index_history(args.cache_dir.resolve(strict=True),
                                                 args.history_dir.resolve(strict=True))
    print(f"已补建 {added}，已有 {existing}，未登记 {unregistered}")
