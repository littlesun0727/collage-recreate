"""Batch-label single-image SFT JSONL files with the v11 analysis prompt."""
import argparse
from getpass import getpass
import base64
from collections import deque
from contextlib import closing, ExitStack
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
import logging
import os
from pathlib import Path
from queue import Empty, Queue
import sqlite3
import sys
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from jsonschema import Draft202012Validator
from filelock import FileLock, Timeout as LockTimeout
from PIL import Image, ImageOps

from collage import vlm

log = logging.getLogger("batch_annotate")


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def annotate(line, root, template, config, timeout):
    row = json.loads(line)
    images = row["images"]
    if not isinstance(images, list) or len(images) != 1 or not isinstance(images[0], str):
        raise ValueError("expected one reference image in images")
    with Image.open(root / images[0]) as source, io.BytesIO() as png:
        oriented = ImageOps.exif_transpose(source).convert("RGBA")
        size = oriented.size
        oriented.save(png, format="PNG")
        oriented.close()
        image_url = {"url": "data:image/png;base64," + base64.b64encode(png.getbuffer()).decode("ascii")}
    model = config["model"]
    mode = "normalized_1000" if model in vlm.NORMALIZED_MODELS else "pixel"
    context = {"coordinate_space": mode}
    if mode == "pixel":
        context["reference_size"] = size
        if model.split("/")[-1].startswith("gpt-"):
            image_url["detail"] = "original"
    schema = vlm.schema(size, mode)
    prompt = vlm.render_prompt(template, "analyze", context, schema)
    parts = [{"type": "text", "text": prompt}, {"type": "text", "text": "reference"},
             {"type": "image_url", "image_url": image_url}]
    payload = {"model": model, "messages": [{"role": "user", "content": parts}],
               "response_format": {"type": "json_object"}}
    effort = config.get("reasoning_effort", "auto")
    if effort == "auto":
        effort = "medium" if model.split("/")[-1] in {"gpt-6.1-sol", "gpt-6.2-sol"} else "default"
    if effort != "default":
        payload["reasoning_effort"] = effort
    headers = {"Content-Type": "application/json"}
    if config.get("api_key"):
        headers["Authorization"] = "Bearer " + config["api_key"]
    request = Request(config["url"], data=encode(payload).encode(), headers=headers)
    with urlopen(request, timeout=timeout) as response:
        choice = json.load(response)["choices"][0]
    if choice.get("finish_reason") not in ("stop", None):
        raise ValueError("incomplete response: " + str(choice.get("finish_reason")))
    value = vlm.normalize(vlm.parse_content(choice["message"]["content"]))
    error = next(Draft202012Validator(schema).iter_errors(value), None)
    if error:
        raise ValueError(f"{error.json_path}: {error.message[:300]}")
    vlm.compile_inventory(value, size, mode)  # Also check downstream geometry and layer constraints.
    row["messages"] = [{"role": "user", "content": "<image>\n" + prompt + "\nreference"},
                       {"role": "assistant", "content": encode(value)}]
    return encode(row)


def restore_jsonl(db, split, output, ok):
    # Repair a partial or missing append after a crash, including pre-streaming runs.
    temp = output.with_suffix(output.suffix + ".tmp")
    with temp.open("w", encoding="utf-8", newline="\n") as stream:
        for result, in db.execute("select result from labels where split=? and ok=? order by rowid", (split, ok)):
            stream.write(result + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    temp.replace(output)


def prepare_output(db, split, output, has_success):
    db.execute("create table if not exists output_offsets(split text primary key, end_byte integer not null)")
    saved = db.execute("select end_byte from output_offsets where split=?", (split,)).fetchone()
    if saved is None:
        if has_success:
            # Legacy checkpoints contain the only copy of some completed rows.
            restore_jsonl(db, split, output, 1)
        elif output.exists() and output.stat().st_size:
            raise ValueError(f"已有输出缺少对应检查点，请核对文件：{output}")
        else:
            output.touch()
        with db:
            db.execute("insert into output_offsets values(?,?)", (split, output.stat().st_size))
            if has_success:
                db.execute("update labels set result=null where split=? and ok=1", (split,))
        if has_success:
            db.execute("vacuum")
        return
    end_byte = saved[0]
    if not output.exists() and end_byte == 0:
        output.touch()
    if not output.exists() or output.stat().st_size < end_byte:
        raise ValueError(f"结果文件缺失或小于已确认长度 {end_byte} 字节，请恢复文件：{output}")
    if output.stat().st_size > end_byte:
        # The process stopped between appending a row and committing its checkpoint.
        with output.open("r+b") as stream:
            stream.truncate(end_byte)


def run_split(db, path, root, args, template, config):
    split = path.stem
    done = {n for n, in db.execute("select n from labels where split=? and ok=1", (split,))}
    output = args.output_dir / (split + ".jsonl")
    log.info("[%s] 准备实时输出 %s，恢复 %d 条已保存标注", split, output, len(done))
    prepare_output(db, split, output, bool(done))
    retries = deque()
    finished = Queue()
    running = {}
    log.info("[%s] 正在统计输入 %s", split, path)
    with path.open(encoding="utf-8-sig") as source:
        total = sum(1 for line in source if line.strip())
    success = len(done)
    failed = retry_count = 0
    next_report = monotonic() + args.log_interval

    def progress():
        completed = success + failed
        sample = ""
        if running:
            n, line, attempt = next(iter(running.values()))
            try:
                image = json.loads(line)["images"][0]
            except (ValueError, KeyError, IndexError, TypeError):
                image = "?"
            sample = f" | 处理中示例 第{n}行 {image} (第{attempt}次)"
        log.info("[%s] 已完成 %d/%d (%.1f%%) | 成功 %d (含续跑跳过 %d) | 失败 %d | 处理中 %d | 待重试 %d | 累计重试入队 %d%s",
                 split, completed, total, 100 * completed / total if total else 100,
                 success, len(done), failed, len(running), len(retries), retry_count, sample)

    progress()
    first_job = True
    with path.open(encoding="utf-8-sig") as source, output.open("ab") as stream, ThreadPoolExecutor(args.concurrency) as pool:
        rows = ((n, line, 1) for n, line in enumerate(source, 1)
                if n not in done and line.strip())
        exhausted = False
        while True:
            # Consume completions in notification order before assigning any free slots.
            while running:
                if monotonic() >= next_report:
                    progress()
                    next_report = monotonic() + args.log_interval
                must_wait = len(running) == args.concurrency or (exhausted and not retries)
                try:
                    if must_wait:
                        future = finished.get(timeout=max(0, next_report - monotonic()))
                    else:
                        future = finished.get_nowait()
                except Empty:
                    if must_wait:
                        continue
                    break
                n, line, attempt = running.pop(future)
                try:
                    result = future.result()
                    ok = 1
                except Exception as exc:
                    reason = f"{type(exc).__name__}: {str(exc)[:450]}"
                    if config.get("api_key"):
                        reason = reason.replace(config["api_key"], "***")
                    retryable = not isinstance(exc, (FileNotFoundError, PermissionError))
                    if isinstance(exc, HTTPError):
                        retryable = exc.code in (408, 409, 425, 429) or exc.code >= 500
                        exc.close()
                        if exc.code in (401, 403):
                            log.error("[%s] 第%d行鉴权失败 HTTP %d", split, n, exc.code)
                            raise RuntimeError(f"endpoint rejected credentials (HTTP {exc.code})") from None
                    if retryable and attempt <= args.max_retries:
                        retries.append((n, line, attempt + 1))
                        retry_count += 1
                        log.warning("[%s] 第%d行 第%d次失败，已排队重试 | %s", split, n, attempt, reason)
                        continue
                    try:
                        images = json.loads(line)["images"]
                    except (ValueError, KeyError, TypeError):
                        images = None
                    result = encode(dict(line=n, images=images, attempts=attempt, error=reason))
                    ok = 0
                    log.error("[%s] 第%d行 最终失败 | %s", split, n, reason)
                if ok:
                    stream.write((result + "\n").encode("utf-8"))
                    stream.flush()
                    os.fsync(stream.fileno())
                with db:
                    if ok:
                        db.execute("update output_offsets set end_byte=? where split=?", (stream.tell(), split))
                    db.execute("insert or replace into labels values(?,?,?,?)", (split, n, ok, None if ok else result))
                success += ok
                failed += 1 - ok
            if retries:
                job = retries.popleft()
            elif not exhausted:
                job = next(rows, None)
                exhausted = job is None
            else:
                job = None
            if job is None:
                if not running:
                    break
                continue
            future = pool.submit(annotate, job[1], root, template, config, args.timeout)
            running[future] = job
            future.add_done_callback(finished.put)
            if first_job:
                progress()
                first_job = False

    progress()
    restore_jsonl(db, split, args.output_dir / (split + ".errors.jsonl"), 0)
    log.info("[%s] 写入完成 %s | 成功 %d | 失败 %d", split, output, success, failed)
    return failed


def legacy_models(log_path, split):
    models = set()
    current = None
    if log_path.exists():
        with log_path.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if " 启动 | 模型 " in line:
                    current = line.split(" 启动 | 模型 ", 1)[1].split(" | ", 1)[0]
                elif current and f" [{split}] 已完成 " in line:
                    models.add(current)
    return models


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path(r"D:\datas\collage-structure-sft-v3"))
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--splits", nargs="+", choices=["train", "validation", "test"])
    group.add_argument("--data", nargs="+", type=Path, help="explicit JSONL path(s)")
    parser.add_argument("--image-root", type=Path, help="default: each JSONL's directory")
    parser.add_argument("--output-dir", type=Path, required=True, help="dedicated output/checkpoint directory")
    parser.add_argument("--prompt", type=Path, default=vlm.contracts.ROOT / "prompts/analyze.md")
    parser.add_argument("--config", type=Path, help="JSON with url, model, reasoning_effort and optional api_key")
    parser.add_argument("--url", help="full HTTP(S) chat/completions URL")
    parser.add_argument("--model")
    parser.add_argument("--legacy-model", help="original model for a legacy checkpoint with missing or ambiguous logs")
    parser.add_argument("--ask-api-key", action="store_true", help="prompt privately if no key is configured")
    parser.add_argument("--reasoning-effort")
    parser.add_argument("--concurrency", type=int, default=100)
    parser.add_argument("--render-previews", action="store_true", help="generate benchmark-style PNGs and a live gallery")
    parser.add_argument("--max-retries", type=int, default=3, help="additional attempts per row")
    parser.add_argument("--timeout", type=int, default=300, help="HTTP socket timeout in seconds")
    parser.add_argument("--log-interval", type=int, default=5, help="seconds between progress updates (default: 5)")
    args = parser.parse_args()
    if min(args.concurrency, args.timeout, args.log_interval) < 1 or args.max_retries < 0:
        parser.error("invalid concurrency, timeout, log interval or retry limit")
    config = json.loads(args.config.read_text(encoding="utf-8-sig")) if args.config else {}
    config = config.get("analysis", config)
    for k in ("url", "model", "reasoning_effort"):
        if getattr(args, k):
            config[k] = getattr(args, k)
    config["api_key"] = os.getenv("COLLAGE_ANALYSIS_KEY") or config.get("api_key")
    if args.ask_api_key and not config["api_key"]:
        config["api_key"] = getpass("API key: ").strip()
        if not config["api_key"]:
            parser.error("API key is empty")
    url = urlsplit(config.get("url", ""))
    if url.scheme not in ("http", "https") or not url.hostname or not config.get("model"):
        parser.error("supply a full --url and --model, or set them in --config")
    template = args.prompt.read_text(encoding="utf-8-sig")
    paths = args.data or [args.data_dir / (s + ".jsonl") for s in (args.splits or ["train", "validation", "test"])]
    if len({p.stem.casefold() for p in paths}) != len(paths):
        parser.error("input filenames must have distinct stems")
    args.output_dir.mkdir(parents=True, exist_ok=True)
    checkpoint = args.output_dir / "checkpoint.sqlite3"
    if any(p.resolve().parent == args.output_dir.resolve() for p in paths):
        parser.error("output directory must be separate from input JSONL files")
    if not checkpoint.exists() and any(args.output_dir.iterdir()):
        parser.error("use an empty output directory for a new run")
    try:
        writer_lock = FileLock(str(checkpoint) + ".lock").acquire(timeout=0)
    except LockTimeout:
        parser.error("another batch is writing to this output directory")
    with writer_lock, closing(sqlite3.connect(checkpoint)) as db, ExitStack() as services:
        log_path = args.output_dir.resolve() / "batch.log"
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                            handlers=[logging.StreamHandler(), logging.FileHandler(log_path, encoding="utf-8")])
        log.info("启动 | 模型 %s | 并发 %d | 数据集 %s | 模板 %s | 日志 %s",
                 config["model"], args.concurrency, ", ".join(p.stem for p in paths), args.prompt, log_path)
        db.execute("create table if not exists runs(split text primary key, signature text)")
        db.execute("create table if not exists labels(split text, n integer, ok integer, result text, primary key(split,n))")
        failures = 0
        if args.render_previews:
            from render_sft_previews import live_previews
            roots = dict.fromkeys(("test", "train", "validation"), args.image_root or args.data_dir)
            roots.update({p.stem: args.image_root or p.parent for p in paths})
            services.enter_context(live_previews(args.output_dir, roots))
        for path in paths:
            root = (args.image_root or path.parent).resolve()
            model = config["model"]
            signature = "model:" + model
            saved = db.execute("select signature from runs where split=?", (path.stem,)).fetchone()
            if saved and saved[0] != signature:
                recorded = db.execute("select count(*) from labels where split=?", (path.stem,)).fetchone()[0]
                output = args.output_dir / (path.stem + ".jsonl")
                if recorded or (output.exists() and output.stat().st_size):
                    if saved[0].startswith("model:"):
                        previous = saved[0][len("model:"):]
                    else:
                        legacy = hashlib.sha256(encode([str(path.resolve()), path.stat().st_size, path.stat().st_mtime_ns,
                            str(root), template, config["url"], model, config.get("reasoning_effort", "auto"),
                            vlm.schema([1, 1], "pixel")]).encode()).hexdigest()
                        candidates = legacy_models(log_path, path.stem)
                        if saved[0] == legacy:
                            previous = model
                        elif len(candidates) == 1:
                            previous = candidates.pop()
                        elif args.legacy_model:
                            previous = args.legacy_model
                        else:
                            parser.error(f"{path.stem} 旧检查点没有模型名，日志无法确认。请用 --legacy-model 指定原模型。")
                    if previous != model:
                        parser.error(f"{path.stem} 已保存模型为 {previous}，当前为 {model}。更换模型请使用新的 --output-dir。")
                    log.info("[%s] 已确认原模型 %s，沿用已有标注", path.stem, model)
            with db:
                db.execute("insert or replace into runs values(?,?)", (path.stem, signature))
            failures += run_split(db, path, root, args, template, config)
    return int(failures > 0)


if __name__ == "__main__":
    sys.exit(main())
