"""联网检索：走模型服务端自带的网页搜索工具（Anthropic 接口的 web_search）。

不自己抓网页，搜索结果和摘要由模型服务返回；返回时带上引用地址，便于核对。
"""

from .config import Config


def search(cfg: Config, query: str, model: str | None = None) -> str:
    m = cfg.model(model)
    if m.provider != "anthropic":
        raise RuntimeError("联网检索需要 anthropic 接口的模型（它支持 web_search 工具）")
    if not m.key():
        raise RuntimeError(f"模型 {m.name} 没有配置 API key")
    import anthropic
    client = anthropic.Anthropic(api_key=m.key(), base_url=m.base_url or None)
    resp = client.messages.create(
        model=m.model, max_tokens=2000,
        tools=[{"type": "web_search_20250305", "name": "web_search", "max_uses": 5}],
        messages=[{"role": "user", "content":
                   f"联网查一下：{query}\n\n"
                   "用中文简短回答，只写查到的事实，附上来源链接。查不到就说查不到。"}])
    texts, sources = [], []
    for b in resp.content:
        if b.type == "text":
            texts.append(b.text)
        elif b.type == "web_search_tool_result":
            for r in getattr(b, "content", []) or []:
                url = getattr(r, "url", None)
                title = getattr(r, "title", None)
                if url and url not in sources:
                    sources.append(url)
    body = "\n".join(t.strip() for t in texts if t.strip())
    if sources:
        body += "\n\n来源：\n" + "\n".join(f"- {u}" for u in sources[:8])
    return body.strip() or "没有查到结果"
