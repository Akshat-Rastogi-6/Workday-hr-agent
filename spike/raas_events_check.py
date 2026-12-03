"""Check the integration-events report (WD_RAAS_INT_EVENTS_URL) before running the live ticket. GET-only.

    python spike/raas_events_check.py

Prints the raw column names Workday sends, then what the backend makes of each row.
"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ["WORKDAY_BACKEND"] = "tenant"

from backends.workday import WorkdayBackend, _parse_event_row      # noqa: E402

b = WorkdayBackend()
body = b._c.get(os.environ["WD_RAAS_INT_EVENTS_URL"], format="json") or {}
rows = body.get("Report_Entry", [])
print(f"{len(rows)} rows")
if rows:
    first = rows[0]
    print("raw keys of row 1:", json.dumps({k: (type(v).__name__ if not isinstance(v, str) else v[:40])
                                             for k, v in first.items()}, indent=1))
    for raw in rows[:3]:
        r = _parse_event_row(raw)
        print("parsed:", None if r is None else {**r, "messages": [m["text"][:80] + "..." for m in r["messages"]]})
print("\nintegrations:", b.find_integrations("currency"))
