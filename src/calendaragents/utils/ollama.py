from __future__ import annotations

import httpx


async def list_models(endpoint: str = "http://localhost:11434") -> list[str]:
    """Return local Ollama model tags."""

    url = f"{endpoint}/api/tags"
    async with httpx.AsyncClient() as client:
        resp = await client.get(url, timeout=5)
        resp.raise_for_status()
        data = resp.json()
        return [m.get("name") for m in data.get("models", []) if m.get("name")]
