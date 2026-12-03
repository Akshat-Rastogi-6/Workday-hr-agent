"""Probe what the tenant exposes for incident mode's live case. GET-only, changes nothing.

    python spike/incident_probe.py

Some endpoints below are educated guesses at Workday REST paths; a 404 just means
"not here", a 401/403 usually means the API client is missing a scope.
"""
import os
from pathlib import Path

import requests
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

rest = os.environ["WD_REST_URL"].rstrip("/")
base = rest.split("/ccx/api/")[0] + "/ccx/api"
tenant = rest.split("/")[-1]
api = lambda service: f"{base}/{service}/{tenant}"

r = requests.post(os.environ["WD_TOKEN_URL"],
                  data={"grant_type": "refresh_token", "refresh_token": os.environ["WD_REFRESH_TOKEN"]},
                  auth=(os.environ["WD_CLIENT_ID"], os.environ["WD_CLIENT_SECRET"]), timeout=30)
print(f"{r.status_code}  token")
r.raise_for_status()
H = {"Authorization": f"Bearer {r.json()['access_token']}"}


def probe(label, url, **params):
    try:
        resp = requests.get(url, headers=H, params=params, timeout=30)
    except requests.RequestException as e:
        print(f"ERR  {label}: {type(e).__name__}")
        return None
    print(f"{resp.status_code}  {label}")
    if not resp.ok:
        print("       ", resp.text[:160].replace("\n", " "))
        return None
    body = resp.json()
    data = body.get("data", body) if isinstance(body, dict) else body
    if isinstance(data, list):
        print(f"       total={body.get('total', len(data))}  first item keys={list(data[0].keys())[:12] if data else []}")
    else:
        print(f"       keys={list(body.keys())[:12]}")
    return body


print("\n--- baseline")
probe("workers (common/v1)", f"{api('common/v1')}/workers", limit=1)

print("\n--- business processes (candidate live case: stuck BP, like INC-04)")
bp = probe("business process events (businessProcess/v1/events)", f"{api('businessProcess/v1')}/events", limit=5)
if bp and bp.get("data"):
    ev = bp["data"][0]
    print("        sample:", {k: ev[k] for k in list(ev)[:6]})
    eid = ev.get("id")
    if eid:
        probe("  one event's steps (events/{id}/eventSteps)", f"{api('businessProcess/v1')}/events/{eid}/eventSteps", limit=5)

print("\n--- WQL data sources (a way to read integration events and BPs without SOAP)")
ds = probe("WQL dataSources (wql/v1/dataSources)", f"{api('wql/v1')}/dataSources", limit=100)
if ds and ds.get("data"):
    hits = [d for d in ds["data"]
            if any(w in (d.get("descriptor") or "").lower() for w in ("integration", "business process", "event"))]
    print(f"        {len(hits)} relevant of {len(ds['data'])} shown:")
    for d in hits[:15]:
        print(f"          {d.get('descriptor')}  alias={d.get('alias')}")

print("\nPaste this whole output to Claude (it contains no secrets).")
