"""Local ONNX inference for BiRefNet General and General Lite."""
from contextlib import contextmanager
from functools import lru_cache
import os
from pathlib import Path
from threading import Lock
from filelock import FileLock, Timeout
from tempfile import gettempdir
from time import sleep

import numpy as np
from PIL import Image
from PIL.PngImagePlugin import PngInfo

from . import cutout_api
from .timings import log

_session_lock = Lock()
LOCAL_INFERENCE_LIMIT = 5


@contextmanager
def inference_slot():
    # All local CLI, server and benchmark processes share these five slots.
    while True:
        for index in range(LOCAL_INFERENCE_LIMIT):
            slot = FileLock(Path(gettempdir()) / f"collage-birefnet-{index}.lock")
            try:
                slot.acquire(timeout=0)
            except Timeout:
                continue
            try:
                yield
            finally:
                slot.release()
            return
        sleep(0.05)


MODEL_DIR = Path(__file__).resolve().parents[1] / "models"


def legacy_selection():
    return not os.getenv("COLLAGE_CUTOUT_MODE") and os.getenv("COLLAGE_BIREFNET_MODEL")


def model_path():
    mode = os.getenv("COLLAGE_CUTOUT_MODE")
    if mode in ("birefnet", "birefnet-light"):
        name = "birefnet-general" if mode == "birefnet" else "birefnet-general-lite"
        return MODEL_DIR / (name + ".onnx")
    selection = os.getenv("COLLAGE_BIREFNET_MODEL") or "birefnet-general-lite"
    if selection == "birefnet-general-light":
        selection = "birefnet-general-lite"
    if selection in ("birefnet-general", "birefnet-general-lite"):
        return MODEL_DIR / (selection + ".onnx")
    return Path(selection).expanduser().resolve()


@lru_cache(maxsize=1)
def session(path, device):
    import onnxruntime as ort
    if not path.is_file():
        raise FileNotFoundError(f"BiRefNet weights missing: {path}; set COLLAGE_BIREFNET_MODEL")
    options = ort.SessionOptions()
    options.intra_op_num_threads = min(6, os.cpu_count() or 1)
    options.inter_op_num_threads = 1
    options.enable_cpu_mem_arena = False
    if device not in ("cpu", "auto", "cuda"):
        raise ValueError("cutout.device must be auto, cpu or cuda")
    cpu, cuda = "CPUExecutionProvider", "CUDAExecutionProvider"
    if device != "cpu" and cuda in ort.get_available_providers():
        try:
            if hasattr(ort, "preload_dlls"):
                ort.preload_dlls()
            engine = ort.InferenceSession(str(path), options, providers=[cuda, cpu])
        except Exception as exc:
            if device == "cuda":
                raise RuntimeError("BiRefNet CUDA initialization failed; check CUDA and cuDNN dependencies") from exc
            log(f"BiRefNet CUDA initialization failed: {exc}; using CPU")
        else:
            if cuda in engine.get_providers():
                if device == "cuda":
                    engine.disable_fallback()
                log(f"BiRefNet {path.stem}: CUDA")
                return engine
            if device == "auto":
                log(f"BiRefNet {path.stem}: CUDA unavailable, using CPU")
                return engine
    if device == "cuda":
        raise RuntimeError("BiRefNet CUDA provider unavailable; check onnxruntime-gpu, NVIDIA driver and CUDA/cuDNN dependencies")
    log(f"BiRefNet {path.stem}: CPU")
    return ort.InferenceSession(str(path), options, providers=[cpu])


def alpha_mask(im, path=None):
    if path is None and os.getenv("COLLAGE_CUTOUT_MODE", "api") == "api" and not legacy_selection():
        return cutout_api.mask(im)
    path = path or model_path()
    with inference_slot():
        # lru_cache alone allows concurrent misses to load duplicate weights.
        with _session_lock:
            engine = session(path, os.getenv("COLLAGE_CUTOUT_DEVICE", "auto"))
        rgb = im.convert("RGB").resize((1024,1024), Image.Resampling.LANCZOS)
        x = np.asarray(rgb, dtype=np.float32)
        x /= max(float(x.max()),1)
        x -= np.array([.485,.456,.406], np.float32)
        x /= np.array([.229,.224,.225], np.float32)
        logits = engine.run(None,{engine.get_inputs()[0].name:np.ascontiguousarray(x.transpose(2,0,1)[None])})[0].squeeze()
    mask = 1 / (1 + np.exp(-np.clip(logits,-50,50)))
    span = float(mask.max()-mask.min())
    if span < .001:
        raise ValueError(f"{path.stem} returned a constant mask")
    mask = np.uint8(255*(mask-mask.min())/span)
    return Image.fromarray(mask).resize(im.size, Image.Resampling.LANCZOS)


def subject(im, folder, asset_id):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder/(asset_id+"-mask.png")
    keep_alpha = im.getchannel("A").getextrema()[0] < 255
    mode = os.getenv("COLLAGE_CUTOUT_MODE", "api")
    if mode not in ("api", "birefnet", "birefnet-light"):
        raise ValueError(f"Unknown cutout mode: {mode}")
    weights = model_path() if mode != "api" or legacy_selection() else None
    source = "source alpha" if keep_alpha else (str(weights) if weights else
             " | ".join((*cutout_api.settings(), cutout_api.PROMPT)))
    alpha = None
    if path.exists():
        with Image.open(path) as cached:
            if cached.info.get("cutout_source") == source:
                alpha = cached.convert("L")
        if alpha is not None and alpha.size != im.size:
            raise ValueError(f"Cached cutout dimensions changed for {asset_id}")
    if alpha is None:
        log(f"{asset_id} cutout: {source}")
        alpha = im.getchannel("A") if keep_alpha else alpha_mask(im, weights)
        if not alpha.point(lambda value: 255 if value > 16 else 0).getbbox():
            raise ValueError(f"Empty cutout for {asset_id}")
        metadata = PngInfo()
        metadata.add_itxt("cutout_source", source)
        alpha.save(path, compress_level=1, pnginfo=metadata)
        preview = im.convert("RGB")
        preview.thumbnail((640,640))
        preview.save(folder/(asset_id+"-source.jpg"),quality=87)
    im.putalpha(alpha)
    preview = im.copy()
    preview.thumbnail((640,640),Image.Resampling.LANCZOS)
    preview.save(folder/(asset_id+"-cutout.png"))
    return im
