"""Render batch_annotate JSONL rows using the benchmark's diagnostic drawing."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
import json
import logging
from pathlib import Path
from threading import Event, Thread

from filelock import FileLock, Timeout
from PIL import Image, ImageOps

from collage.layout.analysis import compile_inventory
from collage.preview import draw_analysis_bbox


def render(job):
    line_number, line, split, image_root, dest = job
    row = json.loads(line)
    image = image_root / row["images"][0]
    relative = Path(split) / f"{line_number:05d}-{image.stem}-{sha256(line).hexdigest()[:12]}.png"
    target = dest / relative
    if not target.exists():
        messages = {m["role"]: m["content"] for m in row["messages"]}
        context = json.loads(next(s for s in messages["user"].splitlines() if s.startswith('{"coordinate_space"')))
        answer = json.loads(messages["assistant"])
        with Image.open(image) as source:
            oriented = ImageOps.exif_transpose(source)
            if tuple(context.get("reference_size", oriented.size)) != oriented.size:
                raise ValueError(f"Image size differs from annotation: {image}")
            inventory = compile_inventory(answer, oriented.size, context["coordinate_space"])
            canvas = draw_analysis_bbox(oriented, inventory)
        tmp = target.with_suffix(".tmp")
        canvas.save(tmp, format="PNG", compress_level=2)
        tmp.replace(target)
    make_thumbnail(target)
    return [split, line_number, image.name, relative.as_posix()]


def make_thumbnail(target):
    thumb = target.parent / "thumbs" / target.with_suffix(".jpg").name
    if thumb.exists():
        return
    thumb.parent.mkdir(exist_ok=True)
    with Image.open(target) as image:
        image.thumbnail((180, 110))
        tmp = thumb.with_suffix(".tmp")
        image.convert("RGB").save(tmp, format="JPEG", quality=80)
        tmp.replace(thumb)


GALLERY = """<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>SFT 标注结果图</title><style>*{box-sizing:border-box}body{margin:0;background:#17211e;color:#eef2ee;font:15px/1.5 'Microsoft YaHei',sans-serif}header{display:flex;gap:12px;align-items:center;padding:12px 3vw;flex-wrap:wrap;background:#24342e}strong{font-size:19px;margin-right:auto}button,select{font:inherit;padding:3px 7px}main{text-align:center;padding:12px}img{max-width:100%;max-height:78vh;display:block;margin:auto}a{color:#bde5da}p{margin:4px 0 10px}small{color:#d1dcd8}</style>
<header><strong>批跑标注结果图</strong><select id="split" aria-label="数据集"></select><button id="prev">上一张</button><select id="row" aria-label="样本"></select><button id="next">下一张</button><label><input type="checkbox" id="follow">跟随最新</label></header>
<style>#pic{height:clamp(160px,calc(100dvh - 255px),78vh);object-fit:contain}#film{display:flex;justify-content:safe center;gap:6px;overflow:hidden;touch-action:pan-y;user-select:none;cursor:grab;margin:12px auto 0;max-width:1100px}#film:active{cursor:grabbing}.tile{flex:0 0 86px;background:#273531;color:#c9d6d1;border:2px solid transparent;border-radius:5px;padding:2px;cursor:inherit;font:12px/16px sans-serif}.tile[aria-current=true]{border-color:#83f0d0;background:#324c43;color:white}.tile img{width:78px;height:49px;object-fit:contain;pointer-events:none}#scrub{width:min(100%,1090px);accent-color:#83f0d0}#counter{font-variant-numeric:tabular-nums}</style>
<main><p><a id="link" target="_blank">打开 PNG 原图</a> · <small>橙色：对象 bbox　青色：照片窗口轮廓　粉色：出框主体</small></p><img id="pic" alt="标注结果图"><div id="film" aria-label="拖动或点击缩略图"></div><input id="scrub" type="range" min="0" max="0" value="0" aria-label="拖动浏览全部标注图"><br><small id="counter"></small></main>
<script>
const el=id=>document.getElementById(id);let all=[],items=[],last='',filmKey='',drag=null,suppressClick=false;
function selectManually(i){el('follow').checked=false;show(i)}
function film(i){
 const strip=el('film'), visible=Math.max(1,Math.min(11,Math.floor((strip.clientWidth+6)/92)));
 const start=Math.max(0,Math.min(i-Math.floor(visible/2),items.length-visible));
 const slice=items.slice(start,start+visible), key=JSON.stringify(slice.map(v=>v[3]));
 if(key!==filmKey){filmKey=key;strip.replaceChildren();
 slice.forEach((v,j)=>{const btn=document.createElement('button'),img=document.createElement('img');btn.className='tile';btn.title=v[2];btn.dataset.i=start+j;
 const path=v[3],idx=path.lastIndexOf('/');img.onerror=()=>{img.onerror=null;img.src=path};img.alt='';img.draggable=false;
 img.src=path.slice(0,idx+1)+'thumbs/'+path.slice(idx+1,-4)+'.jpg';btn.append(img,document.createTextNode('第 '+v[1]+' 行'));strip.append(btn)})}
 for(const b of strip.children)b.setAttribute('aria-current',String(+b.dataset.i===i));
 el('scrub').max=items.length-1;el('scrub').value=i;el('counter').textContent=(i+1)+' / '+items.length;
}
el('film').onpointerdown=e=>{if(e.button!==0)return;suppressClick=false;drag={x:e.clientX,i:+el('row').value,id:e.pointerId}};
el('film').onpointermove=e=>{if(!drag||e.pointerId!==drag.id)return;const dx=drag.x-e.clientX;if(Math.abs(dx)<6&&!suppressClick)return;
 el('film').setPointerCapture(e.pointerId);suppressClick=true;selectManually(drag.i+Math.round(dx/65))};
window.addEventListener('pointerup',()=>{drag=null});window.addEventListener('pointercancel',()=>{drag=null});
el('film').onclick=e=>{const b=e.target.closest('button');if(b&&!suppressClick)selectManually(+b.dataset.i);suppressClick=false};
el('scrub').oninput=e=>selectManually(+e.target.value);window.addEventListener('resize',()=>{if(items.length)film(+el('row').value)});
function show(i){if(!items.length)return;i=Math.max(0,Math.min(i,items.length-1));let v=items[i];el('row').value=i;
if(el('pic').getAttribute('src')!==v[3]){el('pic').src=v[3];el('link').href=v[3]}el('link').textContent=v[2]+' · 打开 PNG';el('prev').disabled=i===0;el('next').disabled=i===items.length-1;film(i)}
function choose(i){items=all.filter(v=>v[0]===el('split').value);el('row').replaceChildren();
items.forEach((v,k)=>el('row').add(new Option('第 '+v[1]+' 行 · '+v[2],k)));show(i)}
function update(rows){const marker=JSON.stringify(rows.map(v=>v[3]));if(marker===last)return;last=marker;all=rows;let s=el('split').value,i=+el('row').value;
el('split').replaceChildren();for(const key of new Set(all.map(v=>v[0])))el('split').add(new Option(key+' ('+all.filter(v=>v[0]===key).length+')',key));
if(all.some(v=>v[0]===s))el('split').value=s;choose(el('follow').checked?Infinity:i)}
el('split').onchange=()=>choose(0);el('row').onchange=()=>show(+el('row').value);el('prev').onclick=()=>show(+el('row').value-1);el('next').onclick=()=>show(+el('row').value+1);
function refresh(){const s=document.createElement('script');s.src='images.js?t='+Date.now();s.onload=s.onerror=()=>s.remove();document.body.append(s)}refresh();setInterval(refresh,5000)
</script></html>"""


def update_previews(output_dir, roots, stop):
    dest = output_dir / "analysis-bbox"
    dest.mkdir(exist_ok=True)
    positions, numbers, groups = {}, {}, {}
    with FileLock(str(dest / ".writer.lock"), timeout=0), ThreadPoolExecutor(4) as pool:
        (dest / "index.html").write_text(GALLERY, encoding="utf-8")
        if not (dest / "images.js").exists():
            (dest / "images.js").write_text("update([]);", encoding="utf-8")
        while True:
            final_pass = stop is None or stop.is_set()
            for split, image_root in roots.items():
                source = output_dir / (split + ".jsonl")
                if not source.exists():
                    continue
                (dest / split).mkdir(exist_ok=True)
                if source.stat().st_size < positions.get(split, 0):
                    positions[split], numbers[split], groups[split] = 0, 0, []
                with source.open("rb") as stream:
                    stream.seek(positions.get(split, 0))
                    while True:
                        jobs = []
                        for _ in range(16):
                            line = stream.readline()
                            if not line.endswith(b"\n"):
                                break
                            numbers[split] = numbers.get(split, 0) + 1
                            positions[split] = stream.tell()
                            jobs.append((numbers[split], line, split, image_root, dest))
                        if not jobs:
                            break
                        groups.setdefault(split, []).extend(pool.map(render, jobs))
                        entries = [entry for group in groups.values() for entry in group]
                        tmp = dest / "images.tmp"
                        tmp.write_text("update(" + json.dumps(entries, ensure_ascii=False) + ");", encoding="utf-8")
                        tmp.replace(dest / "images.js")
                        print(f"{split}: {numbers[split]} PNG", flush=True)
            if final_pass:
                return
            stop.wait(2)


@contextmanager
def live_previews(output_dir, roots):
    stop = Event()
    log = logging.getLogger("batch_annotate")
    def watch():
        try:
            update_previews(output_dir, roots, stop)
        except Timeout:
            log.info("当前目录已有标注图生成器运行")
        except Exception:
            log.exception("标注图生成失败，可用 render_sft_previews.py 补画")
    thread = Thread(target=watch, name="sft-previews")
    thread.start()
    log.info("实时标注图画廊 %s", output_dir.resolve() / "analysis-bbox/index.html")
    try:
        yield
    finally:
        stop.set()
        thread.join()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--output-dir", type=Path, default=Path(__file__).resolve().parent.parent / "collage-recreate-v11-output/sft-v4-analysis")
    ap.add_argument("--image-root", type=Path, default=Path(r"D:\datas\collage-structure-sft-v3"))
    ap.add_argument("--watch", action="store_true", help="also render newly appended rows")
    args = ap.parse_args()
    roots = dict.fromkeys(("test", "train", "validation"), args.image_root)
    update_previews(args.output_dir, roots, Event() if args.watch else None)


if __name__ == "__main__":
    main()
