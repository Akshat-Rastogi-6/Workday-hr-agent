"""Mock backend: answers data questions from the JSON files. No permissions, no model-facing text."""
import copy
import json
from pathlib import Path

from backends.base import Worker, Balance, Pay

DATA = Path(__file__).resolve().parent.parent / "data"

def _load(name):
    return json.loads((DATA / f"{name}.json").read_text(encoding="utf-8"))["data"]


class MockBackend:
    def __init__(self):
        self._workers = _load("workers")
        self._balances = _load("time_off_balances")
        self._comp = _load("compensation")
        self._by_internal = {w["id"]: w for w in self._workers}       # 32-hex id -> raw record
        self._by_wid = {w["workerId"]: w for w in self._workers}      # "10006"  -> raw record
        self._inc = json.loads((DATA / "incidents.json").read_text(encoding="utf-8"))   # incident mode; mutable

    # ---- the ONE place raw records become the shared shape
    def _to_worker(self, w: dict) -> Worker:
        mgr = w["manager"]
        return {
            "workerId": w["workerId"],
            "name": w["descriptor"],
            "title": w["businessTitle"],
            "department": w["primarySupervisoryOrganization"]["descriptor"],
            "location": w["location"]["descriptor"],
            "managerId": self._by_internal[mgr["id"]]["workerId"] if mgr else None,
        }

    # ---- interface
    def current_user_id(self) -> str | None:
        return None        # the mock has no login; identity comes from WORKDAY_USER (see below)

    def get_worker(self, worker_id: str) -> Worker | None:
        w = self._by_wid.get(str(worker_id))
        return self._to_worker(w) if w else None

    def find_workers(self, query: str) -> list[Worker]:
        q = str(query).strip()
        if q.isdigit():
            w = self._by_wid.get(q)
            return [self._to_worker(w)] if w else []
        return [self._to_worker(w) for w in self._workers if q.lower() in w["descriptor"].lower()]

    def direct_reports(self, worker_id: str) -> list[Worker]:
        mgr = self._by_wid.get(str(worker_id))
        if not mgr:
            return []
        return [self._to_worker(w) for w in self._workers
                if w["manager"] and w["manager"]["id"] == mgr["id"]]

    def search(self, department: str, location: str, title: str) -> list[Worker]:
        return [self._to_worker(w) for w in self._workers
                if (not department or department.lower() in w["primarySupervisoryOrganization"]["descriptor"].lower())
                and (not location or location.lower() in w["location"]["descriptor"].lower())
                and (not title or title.lower() in w["businessTitle"].lower())]

    def time_off_balances(self, worker_id: str) -> list[Balance]:
        w = self._by_wid.get(str(worker_id))
        if not w:
            return []
        return [{"plan": b["timeOffPlan"], "balance": b["balance"], "unit": b["unit"]}
                for b in self._balances if b["worker"]["id"] == w["id"]]

    def time_off_plans(self) -> list[str]:
        return sorted({b["timeOffPlan"] for b in self._balances})

    def compensation(self, worker_id: str) -> Pay | None:
        w = self._by_wid.get(str(worker_id))
        if not w:
            return None
        c = next((c for c in self._comp if c["worker"]["id"] == w["id"]), None)
        if c is None:
            return None
        return {"annualBasePay": float(c["annualBasePay"]), "currency": c["currency"]}

    # ================================================================ incident mode
    # Seeded Workday "run phase" data (data/incidents.json): integrations and their runs,
    # business processes, security groups, and extra workers for the 10 catalogue incidents.
    # Kept out of the HR directory on purpose, so the HR tools and their 42 eval cases see
    # exactly the same 200 workers as before. Read methods return copies; the only write
    # path is apply_change(), and only approvals.gated_apply calls it.

    def worker_records(self, query: str) -> list[dict]:
        """Incident workers by Employee ID or name; falls back to the HR directory for anyone else."""
        q = str(query).strip()
        hits = [w for w in self._inc["workers"]
                if w["workerId"] == q or (not q.isdigit() and q.lower() in w["name"].lower())]
        if hits:
            return copy.deepcopy(hits)
        return [{"workerId": w["workerId"], "name": w["name"], "status": "Active", "title": w["title"],
                 "department": w["department"], "requiredFields": {}, "userAccount": "active",
                 "managerId": w["managerId"]}
                for w in self.find_workers(q)]

    def find_integrations(self, query: str) -> list[dict]:
        q = str(query).strip().lower()
        return [{"integrationId": i["id"], "name": i["name"], "type": i["type"], "direction": i["direction"]}
                for i in self._inc["integrations"] if q == i["id"].lower() or q in i["name"].lower()]

    def integration_events(self, integration_id: str, limit: int = 5) -> list[dict]:
        evts = [e for e in self._inc["events"] if e["integrationId"] == integration_id]
        evts.sort(key=lambda e: e["started"], reverse=True)
        return copy.deepcopy(evts[:limit])

    def integration_config(self, integration_id: str) -> dict | None:
        i = next((i for i in self._inc["integrations"] if i["id"] == integration_id), None)
        return copy.deepcopy({"integrationId": i["id"], "name": i["name"], **i["config"]}) if i else None

    def business_processes(self, subject_or_bp_id: str) -> list[dict]:
        key = str(subject_or_bp_id)
        return copy.deepcopy([b for b in self._inc["businessProcesses"]
                              if b["bpId"] == key or b["subjectId"] == key])

    def security_groups(self, worker_id: str) -> dict:
        sg = self._inc["securityGroups"]
        names = {g["groupId"]: g["name"] for g in sg["catalogue"]}
        member = sg["memberships"].get(str(worker_id), ["SG-EMP"])
        return {"groups": [{"groupId": g, "name": names.get(g, g)} for g in member],
                "accessRequirements": [{"access": k, "requiresGroup": v, "groupName": names.get(v, v)}
                                       for k, v in sg["requires"].items()],
                "directReports": list(self._inc["directReports"].get(str(worker_id), []))}

    def duplicate_workers(self) -> list[list[dict]]:
        groups = {}
        for w in self._inc["workers"]:
            groups.setdefault((w["name"].lower(), w["birthDate"]), []).append(w)
            groups.setdefault((w["name"].lower(), w["email"].lower()), []).append(w)
        seen, out = set(), []
        for members in groups.values():
            ids = tuple(sorted(m["workerId"] for m in members))
            if len(ids) > 1 and ids not in seen:
                seen.add(ids)
                out.append(copy.deepcopy(members))
        return out

    def absence_history(self, worker_id: str) -> dict | None:
        a = self._inc["absence"].get(str(worker_id))
        return copy.deepcopy(a) if a else None

    def known_ids(self) -> set[str]:
        """Every record ID a diagnosis may cite as evidence (grounding check)."""
        inc = self._inc
        ids = {w["workerId"] for w in inc["workers"]} | {w["workerId"] for w in self.find_workers("")}
        ids |= {i["id"] for i in inc["integrations"]} | {i["config"]["configId"] for i in inc["integrations"]}
        ids |= {e["eventId"] for e in inc["events"]} | {b["bpId"] for b in inc["businessProcesses"]}
        ids |= {g["groupId"] for g in inc["securityGroups"]["catalogue"]}
        ids |= {e["entryId"] for a in inc["absence"].values() for e in a["entries"]}
        return ids

    # ---------------------------------------------------------------- the only write path

    def apply_change(self, action: str, target: str, change: dict) -> dict:
        """Called only by approvals.gated_apply, after the approval checks."""
        inc = self._inc
        if action == "update_integration_filter":
            i = next(i for i in inc["integrations"] if i["id"] == target)
            before = i["config"]["populationFilter"]
            i["config"]["populationFilter"] = change["populationFilter"]
            return {"before": before, "after": change["populationFilter"]}
        if action == "update_field_mapping":
            i = next(i for i in inc["integrations"] if i["id"] == target)
            before = i["config"]["fieldMappings"].get(change["field"])
            i["config"]["fieldMappings"][change["field"]] = change["source"]
            return {"before": before, "after": change["source"]}
        if action == "reassign_bp_step":
            bp = next(b for b in inc["businessProcesses"] if b["bpId"] == target)
            step = next(s for s in bp["steps"] if s["step"] == change["step"])
            before = step["assigneeId"]
            step["assigneeId"] = change["assigneeId"]
            return {"before": before, "after": change["assigneeId"]}
        if action == "add_security_group":
            groups = inc["securityGroups"]["memberships"].setdefault(target, ["SG-EMP"])
            before = list(groups)
            if change["groupId"] not in groups:
                groups.append(change["groupId"])
            return {"before": before, "after": list(groups)}
        raise ValueError(f"Unknown action {action}")


if __name__ == "__main__":
    b = MockBackend()
    print(b.get_worker("10006"))                   # Stephanie, managerId 10003
    print([w["name"] for w in b.find_workers("Andy")])   # Andy Nair + Randy Weinhage
    print(len(b.direct_reports("10003")))          # 18
    print(b.time_off_balances("10006"))            # 3 plans, unit Days
    print(b.compensation("10006"))                 # 85100.0 GBP
    print(b.compensation("99999"))                 # None
    print(len(b.search("Engineering", "", "")))    # 40