"""Load CLI settings before starting case workers. Keys never enter artifacts."""
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
FIELDS = {
    "vlm": {"url": "COLLAGE_VLM_URL", "analysis_model": "COLLAGE_VLM_MODEL",
            "binding_model": "COLLAGE_BIND_MODEL", "api_key": "COLLAGE_VLM_KEY"},
    "analysis": {"url": "COLLAGE_ANALYSIS_URL", "model": "COLLAGE_VLM_MODEL",
                 "api_key": "COLLAGE_ANALYSIS_KEY", "reasoning_effort": "COLLAGE_ANALYSIS_EFFORT"},
    "binding": {"url": "COLLAGE_BIND_URL", "model": "COLLAGE_BIND_MODEL",
                "api_key": "COLLAGE_BIND_KEY", "reasoning_effort": "COLLAGE_BIND_EFFORT",
                "enable_thinking": "COLLAGE_BIND_ENABLE_THINKING"},
    "cutout": {"concurrency": "COLLAGE_CUTOUT_CONCURRENCY", "mode": "COLLAGE_CUTOUT_MODE", "device": "COLLAGE_CUTOUT_DEVICE", "url": "COLLAGE_CUTOUT_URL",
               "model": "COLLAGE_CUTOUT_MODEL", "api_key": "COLLAGE_CUTOUT_KEY"},
    "reference_clean": {"url": "COLLAGE_CLEAN_URL", "model": "COLLAGE_CLEAN_MODEL",
                        "api_key": "XUNXING_API_KEY"},
    "reveal": {"concurrency": "COLLAGE_REVEAL_CONCURRENCY", "base_url": "COLLAGE_REVEAL_URL", "model": "COLLAGE_REVEAL_MODEL",
               "api_key": "360_API_KEY", "steps": "COLLAGE_REVEAL_STEPS"},
}


def reveal_steps(model, value=None):
    if value is None:
        return 20 if model == "reveal_layer" else 28
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        value = int(value)
    if type(value) is not int or value < 1:
        raise ValueError("reveal.steps 必须是正整数")
    if model == "reveal_layer" and value not in (10, 20, 30):
        raise ValueError("reveal_layer 的 reveal.steps 只能是 10、20 或 30")
    return value


def configure(path=None):
    file = Path(path) if path is not None else ROOT/"api-config.json"
    overrides = {}
    if path is not None or file.exists():
        config = json.loads(file.read_text(encoding="utf-8-sig"))
        if not isinstance(config, dict) or config.keys() - FIELDS.keys():
            raise ValueError(f"API 配置顶层支持 {', '.join(FIELDS)}")
        # Load the legacy shared block first, regardless of JSON field order.
        for section in FIELDS:
            if section not in config:
                continue
            values = config[section]
            fields = FIELDS[section]
            if not isinstance(values, dict) or values.keys() - fields.keys():
                raise ValueError(f"API 配置 {section} 格式错误，支持字段 {', '.join(fields)}")
            for field, value in values.items():
                if field == "concurrency":
                    if type(value) is not int or value < 1:
                        raise ValueError(f"{section}.concurrency must be a positive integer")
                    overrides[fields[field]] = str(value)
                    continue
                if section == "binding" and field == "enable_thinking":
                    if type(value) is not bool:
                        raise ValueError("binding.enable_thinking 必须是 JSON 布尔值 true 或 false")
                    overrides[fields[field]] = "true" if value else "false"
                    continue
                if section == "reveal" and field == "steps":
                    if type(value) is not int:
                        raise ValueError("reveal.steps 必须是正整数")
                    overrides[fields[field]] = str(value)
                    continue
                if not isinstance(value, str):
                    raise ValueError(f"{section}.{field} 必须是字符串")
                value = value.strip()
                if not value:
                    continue
                if section == "cutout" and field == "mode" and value not in {"api", "birefnet", "birefnet-light"}:
                    raise ValueError("cutout.mode must be api, birefnet or birefnet-light")
                if section == "cutout" and field == "device" and value not in {"auto", "cpu", "cuda"}:
                    raise ValueError("cutout.device must be auto, cpu or cuda")
                if field in {"url", "base_url"}:
                    url = urlsplit(value)
                    if url.scheme not in {"http","https"} or not url.hostname or url.username or url.password:
                        raise ValueError(f"{section}.{field} 需要包含 http(s) 协议和主机")
                overrides[fields[field]] = value
    for env_file in (ROOT/".env", ROOT.parent/".env"):
        if env_file.is_file():
            for key, value in dotenv_values(env_file).items():
                if value:
                    os.environ.setdefault(key, value)
    if os.getenv("YIBU_API_KEY"):
        os.environ.setdefault("COLLAGE_VLM_KEY", os.environ["YIBU_API_KEY"])
    os.environ.setdefault("COLLAGE_VLM_MODEL", "gpt-6.2-sol")
    os.environ.setdefault("COLLAGE_BIND_MODEL", "qwen3.8-flash")
    model = overrides.get("COLLAGE_REVEAL_MODEL", os.getenv("COLLAGE_REVEAL_MODEL", "ecommerce_layer"))
    steps = overrides.get("COLLAGE_REVEAL_STEPS")
    if steps is None and "COLLAGE_REVEAL_MODEL" not in overrides:
        steps = os.getenv("COLLAGE_REVEAL_STEPS")
    overrides["COLLAGE_REVEAL_STEPS"] = str(reveal_steps(model, steps))
    os.environ.update(overrides)
