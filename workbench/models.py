"""从模型接口拉取可用的模型列表。

config.toml 的 [[models]] 只是常用的几个，中转上通常还有别的 Claude 和 GPT。这里按
每个中转的地址去问一遍 /v1/models，把 config 里没有的补上，结果缓存一天。
新增的模型沿用那个中转的 key，接口格式按名字判断：claude 开头走 Anthropic，其余走 OpenAI。
"""

import json
import time
from pathlib import Path

from .config import DATA, Config, ModelCfg

CACHE = DATA / "models_cache.json"
TTL = 86400


def _guess_provider(model_id: str) -> str:
    return "anthropic" if model_id.lower().startswith("claude") else "openai"


def _base_for(provider: str, base_url: str) -> str:
    b = (base_url or "").rstrip("/")
    if provider == "openai":
        return b if b.endswith("/v1") else f"{b}/v1"
    return b[:-3] if b.endswith("/v1") else b


def _fetch(base_url: str, key: str) -> list[str]:
    import anthropic
    base = _base_for("anthropic", base_url)
    client = anthropic.Anthropic(api_key=key, base_url=base or None)
    page = client.models.list(limit=100)
    return [m.id for m in page.data]


def relays(cfg: Config) -> dict[str, dict]:
    """按地址归并配置里的中转，各取一把 key 作代表。"""
    out: dict[str, dict] = {}
    for m in cfg.models:
        if m.base_url:
            base = _base_for("openai", m.base_url).removesuffix("/v1")
            out.setdefault(base, {"key": m.key(), "base": base})
    return out


def refresh(cfg: Config) -> str:
    """重新问一遍各中转的模型列表。"""
    cache = _load()
    ok, fail = [], []
    for url, r in relays(cfg).items():
        try:
            cache[url] = {"ts": time.time(), "ids": _fetch(url, r["key"])}
            ok.append(f"{url}（{len(cache[url]['ids'])} 个）")
        except Exception as e:
            fail.append(f"{url}：{str(e)[:120]}")
    _save(cache)
    return ("已更新 " + "，".join(ok) if ok else "") + (("；失败 " + "；".join(fail)) if fail else "")


def _load() -> dict:
    try:
        return json.loads(CACHE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save(cache: dict):
    DATA.mkdir(parents=True, exist_ok=True)
    CACHE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")


def available(cfg: Config, refresh_if_stale: bool = False) -> list[ModelCfg]:
    """配置里的模型加上各中转上发现的其他模型。"""
    cache = _load()
    if refresh_if_stale and any(time.time() - v.get("ts", 0) > TTL for v in cache.values() or [{}]):
        refresh(cfg)
        cache = _load()
    known = {m.name for m in cfg.models} | {m.model for m in cfg.models}
    out = list(cfg.models)
    for url, r in relays(cfg).items():
        ids = cache.get(url, {}).get("ids", [])
        for mid in ids:
            if mid in known:
                continue
            prov = _guess_provider(mid)
            out.append(ModelCfg(name=mid, provider=prov, model=mid,
                                base_url=_base_for(prov, r["base"]), api_key=r["key"]))
            known.add(mid)
    return out


def with_discovered(cfg: Config) -> Config:
    """把发现的模型并进配置对象，助手和服务都用这个。"""
    seen = {m.name for m in cfg.models}
    for m in available(cfg):
        if m.name not in seen:
            cfg.models.append(m)
            seen.add(m.name)
    return cfg
