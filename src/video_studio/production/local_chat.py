"""A structured text-only transport for a pinned locally installed Ollama model."""

import ipaddress
import re
import time
from urllib.parse import urlsplit

import httpx

from video_studio.research.llm import Usage

LAN_NETWORKS = tuple(
    ipaddress.ip_network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
)


def local_endpoint(endpoint: str) -> str:
    url = urlsplit(endpoint)
    if (
        url.scheme != "http"
        or url.username is not None
        or url.password is not None
        or url.query
        or url.fragment
        or url.path not in ("", "/")
        or "%" in endpoint
    ):
        raise ValueError("Use an HTTP URL for the local Ollama service")
    # Resolve only the literal localhost alias. LAN names cannot rebind between validation and the request.
    host = "127.0.0.1" if url.hostname == "localhost" else url.hostname
    try:
        ip = ipaddress.ip_address(host or "")
    except ValueError as exc:
        raise ValueError("Use localhost or a literal private LAN address") from exc
    if not ip.is_loopback and not any(ip.version == net.version and ip in net for net in LAN_NETWORKS):
        raise ValueError("Use a loopback or private LAN address")
    port = 11434 if url.port is None else url.port
    if port < 1:
        raise ValueError("Use a valid Ollama port")
    return f"http://{f'[{ip}]' if ip.version == 6 else ip}:{port}"


class LocalChat:
    def __init__(self, endpoint, model_digest):
        self.url = local_endpoint(endpoint)
        if not re.fullmatch(r"[0-9a-f]{64}", model_digest):
            raise ValueError("Model digest must be 64 lowercase hexadecimal characters")
        self.digest = model_digest

    def structured(self, step, model, system, user, schema, budget, temperature=0.2, images=None):
        budget.check(step)
        if images:
            raise ValueError("Text role received an image")
        started = time.monotonic()
        with httpx.Client(base_url=self.url, trust_env=False, follow_redirects=False) as client:
            tags = client.get("/api/tags", timeout=6)
            tags.raise_for_status()
            # A remote-model alias has no local weights. Local-only chat requires the named GGUF digest.
            entries = tags.json()["models"]
            matches = [
                m
                for m in entries
                if m["name"] == model
                and m.get("digest") == self.digest
                and m.get("details", {}).get("format") == "gguf"
                and not m.get("remote_model")
                and not m.get("remote_host")
            ]
            if not matches:
                raise ValueError("Pinned local model unavailable. Check Ollama tags.")
            metadata = client.post("/api/show", json={"model": model}, timeout=6)
            metadata.raise_for_status()
            info = metadata.json()
            if info.get("remote_model") or info.get("remote_host") or info.get("details", {}).get("format") != "gguf":
                raise ValueError("Cloud Ollama models cannot run local production roles")
            budget.check(step)
            response = client.post(
                "/api/chat",
                timeout=min(180, budget.seconds_left()),
                json={
                    "model": model,
                    "stream": False,
                    "format": schema.model_json_schema(),
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                    "options": {
                        "temperature": temperature,
                        "seed": 27,
                        "num_predict": 1500,
                        "num_ctx": 8192,
                    },
                },
            )
            response.raise_for_status()
            reply = response.json()
        budget.usage.append(
            Usage(
                step,
                model,
                int(reply.get("prompt_eval_count", 0)),
                int(reply.get("eval_count", 0)),
                0,
                round(time.monotonic() - started, 3),
            )
        )
        if reply.get("message", {}).get("tool_calls"):
            raise ValueError("Tools are disabled for production roles")
        if not reply.get("done") or reply.get("done_reason") == "length":
            raise ValueError("Incomplete local model response")
        return schema.model_validate_json(reply["message"]["content"])
