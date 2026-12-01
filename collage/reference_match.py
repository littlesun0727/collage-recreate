"""Local reference retrieval and registration. Coordinates map query edges into the template."""
import heapq
import sqlite3
from contextlib import closing
from dataclasses import dataclass

import cv2 as cv
import numpy as np
from PIL import Image
from .storage import read
from .timings import log


SIDE = 320
DATABASE = "reference-match-v1.sqlite3"

def detail_boxes(size):
    w, h = size
    pw, ph = min(w, 96), min(h, 96)
    for x in (.2, .5, .8):
        for y in (.2, .5, .8):
            l, t = round((w-pw)*x), round((h-ph)*y)
            yield l, t, l+pw, t+ph


def thumbnail(path):
    with Image.open(path) as image:
        rgba = image.convert("RGBA")
        thumb = np.asarray(rgba)
        alpha = cv.resize(thumb[:, :, 3], (SIDE, SIDE), interpolation=cv.INTER_AREA)
        if rgba.getchannel("A").getextrema()[0] == 255:
            rgb = cv.resize(thumb[:, :, :3], (SIDE, SIDE), interpolation=cv.INTER_AREA)
        else:
            white = Image.new("RGBA", image.size, "white")
            white.alpha_composite(rgba)
            rgb = cv.resize(np.asarray(white.convert("RGB")), (SIDE, SIDE), interpolation=cv.INTER_AREA)
    return np.dstack((rgb, alpha))


def fingerprint(thumb):
    gray = cv.cvtColor(thumb, cv.COLOR_RGBA2GRAY)
    block = cv.resize(gray, (32, 32), interpolation=cv.INTER_AREA).astype("float32")
    low = cv.dct(block)[:8, :8].flatten()[1:]
    return int.from_bytes(np.packbits(low > np.median(low)).tobytes(), "big")


def record(root, key, folder, path, size, replaces=None):
    thumb = thumbnail(path)
    ok, encoded = cv.imencode(".png", thumb)
    if not ok:
        raise ValueError("Cannot encode reference thumbnail")
    with Image.open(path) as image:
        patches = [np.array(image.crop(box).convert("L")) for box in detail_boxes(size)]
        regions = []
        analysis_file = root/folder/"analysis.json"
        if analysis_file.is_file():
            for obj in read(analysis_file)["objects"]:
                if obj["kind"] == "text" and obj.get("text"):
                    l,t,r,b = obj["bbox"]
                    region = image.crop((l,t,r,b)).convert("L")
                    region.thumbnail((160,64), Image.Resampling.LANCZOS)
                    _, pixels = cv.imencode(".png", np.asarray(region))
                    regions.append((key, obj["id"], l,t,r,b, pixels.tobytes()))
    _, native = cv.imencode(".png", np.vstack(patches))
    with closing(sqlite3.connect(root/DATABASE)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS refs
                   (key TEXT PRIMARY KEY, folder TEXT, width INTEGER, height INTEGER,
                    hash TEXT, preview BLOB, preferred TEXT)""")
        db.execute("INSERT OR REPLACE INTO refs VALUES (?,?,?,?,?,?,NULL)",
                   (key, folder, *size, hex(fingerprint(thumb)), encoded.tobytes()))
        db.execute("CREATE TABLE IF NOT EXISTS details (key TEXT PRIMARY KEY, samples BLOB)")
        db.execute("INSERT OR REPLACE INTO details VALUES (?,?)", (key, native.tobytes()))
        db.execute("""CREATE TABLE IF NOT EXISTS regions
                   (key TEXT, id TEXT, l INTEGER, t INTEGER, r INTEGER, b INTEGER,
                    pixels BLOB, PRIMARY KEY(key,id))""")
        db.execute("DELETE FROM regions WHERE key=?", (key,))
        db.executemany("INSERT INTO regions VALUES (?,?,?,?,?,?,?)", regions)
        if replaces and replaces != key:
            db.execute("UPDATE refs SET preferred=? WHERE key=? OR preferred=?", (key, replaces, replaces))


def retire_folder(root, folder):
    if not (root/DATABASE).is_file():
        return
    with closing(sqlite3.connect(root/DATABASE)) as db, db:
        for table in ("details", "regions"):
            db.execute(f"DELETE FROM {table} WHERE key IN (SELECT key FROM refs WHERE folder=?)", (folder,))
        db.execute("DELETE FROM refs WHERE folder=?", (folder,))


def known(root, key):
    if not (root/DATABASE).is_file():
        return None
    with closing(sqlite3.connect(root/DATABASE)) as db:
        return db.execute("""SELECT r.folder, p.key, p.folder, p.width, p.height
                          FROM refs r LEFT JOIN refs p ON p.key=r.preferred WHERE r.key=?""", (key,)).fetchone()


def text_regions_match(db, key, path, box):
    regions = db.execute("SELECT id,l,t,r,b,pixels FROM regions WHERE key=?", (key,)).fetchall()
    if not regions:
        return True
    left, top, right, bottom = box
    with Image.open(path) as image:
        sx, sy = image.width/(right-left), image.height/(bottom-top)
        for oid,l,t,r,b,pixels in regions:
            x0, y0, x1, y1 = max(l,left), max(t,top), min(r,right), min(b,bottom)
            if x1 <= x0 or y1 <= y0:
                log(f"裁边完全移除文字区域 {oid}，无法核对")
                return False
            bounds = (round((x0-left)*sx), round((y0-top)*sy), round((x1-left)*sx), round((y1-top)*sy))
            region = image.crop(bounds).convert("L")
            template = cv.imdecode(np.frombuffer(pixels, np.uint8), cv.IMREAD_GRAYSCALE)
            h, w = template.shape
            template = template[round((y0-t)*h/(b-t)):round((y1-t)*h/(b-t)),
                                round((x0-l)*w/(r-l)):round((x1-l)*w/(r-l))]
            h, w = template.shape
            if not w or not h:
                return False
            if min(region.size) < min(8, h, w):
                log(f"文字区域 {oid} 尺寸过小，无法确认")
                return False
            dims = (min(w,region.width), min(h,region.height))
            current = cv.GaussianBlur(np.asarray(region.resize(dims, Image.Resampling.LANCZOS)), (5,5), 1)
            template = cv.GaussianBlur(cv.resize(template, dims, interpolation=cv.INTER_AREA), (5,5), 1)
            # Ignore subpixel sampling differences along a stroke but retain local
            # gains and losses of ink in either direction.
            kernel = np.ones((3,3), np.uint8)
            diff = cv.max(cv.subtract(current, cv.dilate(template,kernel)),
                          cv.subtract(template, cv.dilate(current,kernel)))
            local = cv.blur(diff, (min(w,8),min(h,8)))
            if diff.mean() > 10 or local.max() > 35:
                log(f"文字区域 {oid} 局部核对未通过")
                return False
    return True


def alignment(query, template):
    gray = cv.cvtColor(query, cv.COLOR_RGBA2GRAY)
    target = cv.cvtColor(template, cv.COLOR_RGBA2GRAY)
    try:
        _, matrix = cv.findTransformECC(gray, target, np.eye(2, 3, dtype=np.float32), cv.MOTION_AFFINE,
                                        (cv.TERM_CRITERIA_COUNT | cv.TERM_CRITERIA_EPS, 40, 1e-5))
    except cv.error:
        log("相似核对未通过：无法稳定对齐")
        return None
    # Delivery supports a crop and scale, not shear or rotation.
    if max(abs(matrix[0, 1]), abs(matrix[1, 0])) > .003:
        log("相似核对未通过：旋转或剪切超限")
        return None
    matrix[0, 1] = matrix[1, 0] = 0
    if not np.isfinite(matrix).all():
        return None
    left, top = matrix[:, 2] / SIDE
    right, bottom = left + matrix[0, 0], top + matrix[1, 1]
    edges = [left, top, right, bottom]
    margins = [left, top, 1-right, 1-bottom]
    if min(margins) < -.002 or max(margins) > .018:
        log(f"相似核对未通过：边界超限 {margins}")
        return None
    aligned = cv.warpAffine(template, matrix, (SIDE, SIDE), flags=cv.INTER_LINEAR | cv.WARP_INVERSE_MAP,
                            borderMode=cv.BORDER_REPLICATE)
    diff = cv.absdiff(cv.GaussianBlur(aligned, (5, 5), 1), cv.GaussianBlur(query, (5, 5), 1))
    for error in (diff[:, :, :3].mean(2), diff[:, :, 3]):
        if (error.mean() > 6 or error.reshape(10, 32, 10, 32).mean((1, 3)).max() > 20
                or error.reshape(40, 8, 40, 8).mean((1, 3)).max() > 42):
            log(f"相似核对未通过：像素差异，整图均值 {error.mean():.2f}，最大局部均值 {error.reshape(40,8,40,8).mean((1,3)).max():.2f}")
            return None
    return tuple(float(np.clip(edge, 0, 1)) if abs(margin) > .0015 else end
                 for edge, margin, end in zip(edges, margins, (0, 0, 1, 1)))


@dataclass
class Match:
    key: str
    size: tuple
    box: tuple


def find(root, entries, path, size):
    if not (root/DATABASE).is_file():
        return None
    query = thumbnail(path)
    digest = fingerprint(query)
    with closing(sqlite3.connect(root/DATABASE)) as db:
        rows = db.execute("SELECT key,folder,width,height,hash FROM refs WHERE preferred IS NULL")
        distances = (((int(h, 16) ^ digest).bit_count(), key, w, hgt)
            for key, folder, w, hgt, h in rows if entries.get(key) == folder
            and abs((w/hgt)/(size[0]/size[1])-1) <= .045)
        candidates = heapq.nsmallest(3, distances)
        log(f"相似匹配候选 {len(candidates)} 个：" + ", ".join(f"{k[:12]} 距离={d}" for d,k,_,_ in candidates))
        result = None
        for distance, key, w, h in candidates:
            if distance > 18:
                log("剩余候选指纹距离超过 18")
                break
            log(f"核对候选 {key[:12]}")
            data, = db.execute("SELECT preview FROM refs WHERE key=?", (key,)).fetchone()
            template = cv.imdecode(np.frombuffer(data, np.uint8), cv.IMREAD_UNCHANGED)
            edges = alignment(query, template)
            if edges is None:
                continue
            box = tuple(round(n*d) for n, d in zip(edges, (w, h, w, h)))
            left, top, right, bottom = box
            # Reject aspect changes that the fitted crop does not explain.
            if abs(((right-left)/(bottom-top))/(size[0]/size[1])-1) > max(.004, 1.5/min(size)):
                log("相似核对未通过：裁切区域与输入宽高比不符")
                continue
            if not text_regions_match(db, key, path, box):
                continue
            if result is not None:
                log("多个模板通过核对，按未命中处理")
                return None
            result = Match(key, (w, h), box)
        return result


def higher_detail(root, path, size, match):
    left, top, right, bottom = match.box
    sx, sy = size[0]/(right-left), size[1]/(bottom-top)
    if min(sx, sy) < 1:
        return False
    with closing(sqlite3.connect(root/DATABASE)) as db:
        data, = db.execute("SELECT samples FROM details WHERE key=?", (match.key,)).fetchone()
    patches = np.vsplit(cv.imdecode(np.frombuffer(data, np.uint8), cv.IMREAD_GRAYSCALE), 9)
    sharper = 0
    # Compare native samples with plausible enlargements of the actual cached
    # pixels. A larger noise residual alone is insufficient to promote a template.
    with Image.open(path) as image:
        for old, (l,t,r,b) in zip(patches, detail_boxes(match.size)):
            x0, y0 = max(0, round((l+4-left)*sx)), max(0, round((t+4-top)*sy))
            x1, y1 = min(size[0], round((r-4-left)*sx), x0+256), min(size[1], round((b-4-top)*sy), y0+256)
            if x1-x0 < 12 or y1-y0 < 12:
                continue
            patch = np.asarray(image.crop((x0,y0,x1,y1)).convert("L"))
            sample_box = (x0/sx+left-l, y0/sy+top-t, x1/sx+left-l, y1/sy+top-t)
            simulated = np.asarray(Image.fromarray(old).resize((x1-x0,y1-y0), Image.Resampling.BICUBIC, sample_box))
            if np.percentile(cv.absdiff(patch, simulated), 95) <= 6:
                continue
            if min(sx, sy) < 1.10:
                # At comparable resolutions look for stronger edges in several
                # distinct regions rather than promoting from a single noisy patch.
                def edge_strength(tile):
                    smooth = cv.GaussianBlur(tile, (5,5), 1)
                    return np.percentile(cv.magnitude(cv.Sobel(smooth,cv.CV_32F,1,0),
                                                      cv.Sobel(smooth,cv.CV_32F,0,1)), 90)
                old_strength = edge_strength(simulated)
                sharper += edge_strength(patch) > max(old_strength*1.3, old_strength+12)
                if sharper >= 3:
                    return True
                continue
            dims = max(1, round((x1-x0)/sx)), max(1, round((y1-y0)/sy))
            restored = cv.resize(cv.resize(patch, dims, interpolation=cv.INTER_AREA),
                                 (x1-x0,y1-y0), interpolation=cv.INTER_CUBIC)
            if np.percentile(cv.absdiff(patch, restored), 95) < 7:
                continue
            xs, ys = np.meshgrid((np.arange(x0,x1,dtype="float32")+.5)/sx+left-l-.5,
                                 (np.arange(y0,y1,dtype="float32")+.5)/sy+top-t-.5)
            for mode in (cv.INTER_LINEAR, cv.INTER_CUBIC, cv.INTER_LANCZOS4, cv.INTER_NEAREST):
                simulated = cv.remap(old, xs, ys, mode, borderMode=cv.BORDER_REPLICATE)
                if np.percentile(cv.absdiff(patch, simulated), 95) <= 6:
                    break
            else:
                return True
    return False
