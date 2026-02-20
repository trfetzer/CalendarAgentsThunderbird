"""Minimal authorization & audit UI with config editing and Ollama model picker."""

from __future__ import annotations

import asyncio
from pathlib import Path

from flask import Flask, jsonify, request

from ..config import AgentConfig, save_config
from ..state.store import StateStore
from ..utils.ollama import list_models


def create_app(config: AgentConfig, config_path: Path) -> Flask:
    app = Flask(__name__)
    state = StateStore(config.state_path)

    @app.get("/health")
    def health() -> tuple[dict, int]:
        return {"status": "ok", "email": config.email, "model": config.ollama.model}, 200

    @app.post("/authorize")
    def authorize() -> tuple[dict, int]:
        data = request.get_json(force=True)
        # TODO: verify signature of request, issue signed authorization token
        decision = data.get("decision", "reject")
        return jsonify({"authorized": decision in {"approve_once", "approve_class"}}), 200

    @app.get("/audit")
    def audit() -> tuple[dict, int]:
        records = state.list_audit(limit=200)
        payload = [
            {
                "id": r.id,
                "event_type": r.event_type,
                "meeting_id": r.meeting_id,
                "payload": r.payload,
                "created_at": r.created_at.isoformat(),
            }
            for r in records
        ]
        return jsonify(payload), 200

    @app.get("/config")
    def get_config() -> tuple[dict, int]:
        return jsonify(
            {
                "email": config.email,
                "ollama_model": config.ollama.model,
                "ollama_endpoint": config.ollama.endpoint,
                "ollama_temperature": config.ollama.temperature,
                "meeting_title": config.meeting_title,
                "meeting_location": config.meeting_location,
                "meeting_description": config.meeting_description,
                "default_duration_minutes": config.default_duration_minutes,
                "persona": config.persona,
            }
        ), 200

    @app.put("/config")
    def update_config() -> tuple[dict, int]:
        data = request.get_json(force=True)
        model = data.get("ollama_model")
        temperature = float(data.get("ollama_temperature", config.ollama.temperature))
        endpoint = data.get("ollama_endpoint", config.ollama.endpoint)
        if model:
            config.ollama.model = model
        config.ollama.temperature = temperature
        config.ollama.endpoint = endpoint
        if "meeting_title" in data:
            config.meeting_title = data.get("meeting_title") or config.meeting_title
        if "meeting_location" in data:
            config.meeting_location = data.get("meeting_location") or ""
        if "meeting_description" in data:
            config.meeting_description = data.get("meeting_description") or ""
        if "default_duration_minutes" in data:
            try:
                config.default_duration_minutes = int(data.get("default_duration_minutes"))
            except Exception:
                pass
        if "persona" in data:
            config.persona = data.get("persona") or config.persona
        save_config(config_path, config)
        return jsonify({"status": "updated"}), 200

    @app.get("/ollama/models")
    def ollama_models() -> tuple[dict, int]:
        try:
            models = asyncio.run(list_models(config.ollama.endpoint))
            return jsonify({"models": models}), 200
        except Exception as exc:
            return jsonify({"error": str(exc)}), 500

    @app.get("/config/ui")
    def config_ui() -> tuple[str, int, dict]:
        html = f"""
<!DOCTYPE html>
<html lang=\"en\">
<head>
  <meta charset=\"UTF-8\" />
  <title>Agent Config</title>
  <style>
    body {{ font-family: Arial, sans-serif; margin: 24px; max-width: 520px; }}
    label {{ display: block; margin-top: 12px; font-weight: 600; }}
    select, input {{ width: 100%; padding: 8px; margin-top: 4px; }}
    button {{ margin-top: 16px; padding: 10px 14px; }}
    .status {{ margin-top: 12px; color: #0a5; }}
  </style>
</head>
<body>
  <h2>Ollama Settings</h2>
  <label for=\"model\">Model</label>
  <select id=\"model\"></select>

  <label for=\"temp\">Temperature</label>
  <input type=\"number\" id=\"temp\" step=\"0.05\" min=\"0\" max=\"1\" value=\"{config.ollama.temperature}\">

  <label for=\"endpoint\">Endpoint</label>
  <input type=\"text\" id=\"endpoint\" value=\"{config.ollama.endpoint}\">

  <h2 style=\"margin-top:24px;\">Meeting Defaults</h2>
  <label for=\"title\">Title</label>
  <input type=\"text\" id=\"title\" value=\"{config.meeting_title}\">

  <label for=\"location\">Location / Link</label>
  <input type=\"text\" id=\"location\" value=\"{config.meeting_location}\">

  <label for=\"desc\">Description</label>
  <input type=\"text\" id=\"desc\" value=\"{config.meeting_description}\">

  <label for=\"duration\">Default Duration (minutes)</label>
  <input type=\"number\" id=\"duration\" min=\"15\" max=\"240\" step=\"5\" value=\"{config.default_duration_minutes}\">

  <label for=\"persona\">Persona</label>
  <select id=\"persona\">
    <option value=\"concise\">concise</option>
    <option value=\"warm\">warm</option>
    <option value=\"friendly\">friendly</option>
  </select>

  <button onclick=\"save()\">Save</button>
  <div class=\"status\" id=\"status\"></div>

  <script>
    async function load() {{
      const modelsRes = await fetch('/ollama/models');
      const modelsData = await modelsRes.json();
      const select = document.getElementById('model');
      select.innerHTML = '';
      (modelsData.models || []).forEach(m => {{
        const opt = document.createElement('option');
        opt.value = m; opt.textContent = m;
        select.appendChild(opt);
      }});
      const cfgRes = await fetch('/config');
      const cfg = await cfgRes.json();
      if (cfg.ollama_model) select.value = cfg.ollama_model;
      if (cfg.persona) document.getElementById('persona').value = cfg.persona;
    }}
    async function save() {{
      const body = {{
        ollama_model: document.getElementById('model').value,
        ollama_temperature: parseFloat(document.getElementById('temp').value),
        ollama_endpoint: document.getElementById('endpoint').value,
        meeting_title: document.getElementById('title').value,
        meeting_location: document.getElementById('location').value,
        meeting_description: document.getElementById('desc').value,
        default_duration_minutes: parseInt(document.getElementById('duration').value, 10),
        persona: document.getElementById('persona').value
      }};
      const res = await fetch('/config', {{method: 'PUT', headers: {{'Content-Type': 'application/json'}}, body: JSON.stringify(body)}});
      const data = await res.json();
      document.getElementById('status').textContent = data.status ? 'Saved' : (data.error || 'Error');
    }}
    load();
  </script>
</body>
</html>
"""
        return html, 200, {"Content-Type": "text/html"}

    return app
