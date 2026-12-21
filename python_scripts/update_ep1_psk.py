#!/usr/bin/env python3
"""Answer ESPHome reauth flows with the key from each device's YAML.
No .storage writes, no restart needed."""
import asyncio
import json
import re
import sys
from pathlib import Path

import aiohttp
import yaml
from secret_manager import SecretsManager

ESPHOME_DIR = Path("/config/esphome")
CORE_ENTRIES = Path("/config/.storage/core.config_entries")  # read-only

s = SecretsManager()
HA_URL = s["ha_url"].rstrip("/")
TOKEN = s["ha_access_token"]


class Loader(yaml.SafeLoader):
    pass


Loader.add_multi_constructor(
    "!",
    lambda l, sfx, n: {
        "__tag__": sfx,
        "value": l.construct_scalar(n) if isinstance(n, yaml.ScalarNode) else None,
    },
)


def load_secrets() -> dict:
    p = ESPHOME_DIR / "secrets.yaml"
    if not p.exists():
        return {}
    return yaml.safe_load(p.read_text(encoding="utf-8")) or {}


def read_device(path: Path, secrets: dict):
    cfg = yaml.load(path.read_text(encoding="utf-8"), Loader=Loader)
    if not isinstance(cfg, dict):
        return None
    subs = cfg.get("substitutions") or {}

    def resolve(v):
        if v is None:
            return None
        if isinstance(v, dict):
            return secrets.get(v["value"]) if v.get("__tag__") == "secret" else None
        return re.sub(r"\$\{?(\w+)\}?", lambda m: str(subs.get(m.group(1), m.group(0))), str(v))

    name = resolve((cfg.get("esphome") or {}).get("name"))
    key = resolve(((cfg.get("api") or {}).get("encryption") or {}).get("key"))
    return (name, key) if name and key else None


def esphome_entries() -> dict:
    entries = json.loads(CORE_ENTRIES.read_text(encoding="utf-8"))["data"]["entries"]
    return {e["entry_id"]: e for e in entries if e.get("domain") == "esphome"}


async def main():
    secrets = load_secrets()
    devices = {}
    for p in sorted(ESPHOME_DIR.glob("*.yaml")):
        if p.name == "secrets.yaml":
            continue
        try:
            d = read_device(p, secrets)
        except Exception as e:
            print(f"[WARN] {p.name}: {e}")
            continue
        if d:
            devices[d[0]] = d[1]

    entries = esphome_entries()
    headers = {"Authorization": f"Bearer {TOKEN}"}
    ws_url = HA_URL.replace("http", "ws", 1) + "/api/websocket"

    async with aiohttp.ClientSession() as session:
        async with session.ws_connect(ws_url) as ws:
            await ws.receive_json()  # auth_required
            await ws.send_json({"type": "auth", "access_token": TOKEN})
            if (await ws.receive_json()).get("type") != "auth_ok":
                sys.exit("[ERROR] HA websocket auth failed")
            await ws.send_json({"id": 1, "type": "config_entries/flow/progress"})
            flows = (await ws.receive_json()).get("result", [])

        fixed, unresolved = [], []
        for f in flows:
            ctx = f.get("context", {})
            if f.get("handler") != "esphome" or ctx.get("source") != "reauth":
                continue
            entry = entries.get(ctx.get("entry_id"))
            if not entry:
                continue
            name = entry["data"].get("device_name") or entry["title"]
            key = devices.get(name)
            if f.get("step_id") != "reauth_confirm" or not key:
                unresolved.append(name)
                continue
            async with session.post(
                f"{HA_URL}/api/config/config_entries/flow/{f['flow_id']}",
                headers=headers,
                json={"noise_psk": key},
            ) as r:
                res = await r.json()
            ok = res.get("type") == "abort" and res.get("reason") == "reauth_successful"
            (fixed if ok else unresolved).append(name)
            print(f"[{'OK' if ok else 'FAIL'}] {name}: {res.get('reason') or res.get('errors')}")

        if fixed or unresolved:
            lines = [f"Re-keyed: {', '.join(fixed)}"] if fixed else []
            if unresolved:
                lines.append(f"Needs attention: {', '.join(unresolved)}")
            await session.post(
                f"{HA_URL}/api/services/persistent_notification/create",
                headers=headers,
                json={"title": "ESPHome keys", "message": "\n".join(lines)},
            )
        else:
            print("[INFO] No ESPHome reauth flows pending.")


if __name__ == "__main__":
    asyncio.run(main())