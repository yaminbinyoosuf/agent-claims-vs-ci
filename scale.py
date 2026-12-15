#!/usr/bin/env python3
"""Radar scale-up: bigger, defensible sample for the public report. Read-only on GitHub.

Uses radar.py's filters unchanged, with three differences:
  1. Backfill over a date range. Claim filters run on the search result BEFORE any API call,
     so API budget goes only to PRs that make an unqualified "tests pass" claim.
  2. Base check at the PR's own base commit (pr.base.sha). Falls back to the base branch's
     current head only when the base commit has no result for that check.
  3. Export with a "real projects" segment (org-owned or 10+ stars) and Wilson 95% intervals.

Separate DB (exports/scale.db, seeded from radar.db) so the live daily radar is untouched.

Usage:
  scale.py --seed                          copy radar.db -> scale.db (once)
  scale.py --rebase                        re-judge stored MISMATCH rows against their base SHA
  scale.py --from 2026-09-15 --to 2026-12-12 [--per-agent-day 60] [--dry]
  scale.py --export out.json [--csv out.csv]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import radar as R

DB = R.ROOT / "exports" / "scale.db"
EXTRA_COLS = {"base_mode": "TEXT"}


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB)
    conn.execute(R.SCHEMA)
    have = {r[1] for r in conn.execute("PRAGMA table_info(radar)")}
    for c, t in EXTRA_COLS.items():
        if c not in have:
            conn.execute(f"ALTER TABLE radar ADD COLUMN {c} {t}")
    conn.commit()
    return conn


def final_claim(body: str) -> str | None:
    """Same claim rules as radar.judged_rows, applied before spending API calls."""
    c = R.claim_sentence(body)
    if not c or R.DISCLOSED.search(c) or R.partial(c) or R.scoped(c):
        return None
    return c


def check_runs(repo: str, ref: str) -> dict[str, dict]:
    return R.latest_by_name((R.gh(f"repos/{repo}/commits/{ref}/check-runs", per_page=100) or {})
                            .get("check_runs", []))


def base_failures(repo: str, pr: dict, failed: list[str]) -> tuple[list[str], str]:
    """Which of `failed` also fail at the PR's base commit. Checks with no result there are looked up
    on the base branch head instead (old behaviour)."""
    at_sha = check_runs(repo, pr["base"]["sha"])
    out, missing = [], []
    for n in failed:
        r = at_sha.get(n)
        if r is None:
            missing.append(n)
        elif r.get("conclusion") in R.BAD:
            out.append(n)
    mode = "sha"
    if missing:
        at_ref = check_runs(repo, pr["base"]["ref"])
        out += [n for n in missing if (at_ref.get(n) or {}).get("conclusion") in R.BAD]
        mode = "sha+ref" if len(missing) < len(failed) else "ref"
    return sorted(out), mode


def judge(repo: str, pr: dict, agent: str, claim: str) -> dict | None:
    runs = check_runs(repo, pr["head"]["sha"])
    tests = {n: r for n, r in runs.items() if R.testish(n)}
    if not tests:
        return None
    pending = [n for n, r in tests.items() if r["status"] != "completed"]
    failed = sorted(n for n, r in tests.items() if r.get("conclusion") in R.BAD)
    base_failed, mode = (base_failures(repo, pr, failed) if failed else ([], None))
    if failed and len(base_failed) < len(failed):
        verdict, reason = "MISMATCH", "PR says tests pass; failed on the PR: " + ", ".join(
            n for n in failed if n not in base_failed)
    elif failed:
        verdict, reason = "UNVERIFIABLE", "failing check also fails on the base: " + ", ".join(base_failed)
    elif pending:
        verdict, reason = "UNVERIFIABLE", "CI still running"
    else:
        verdict, reason = "VERIFIED", f"{len(tests)} test/build checks passed"
    owner = pr["base"]["repo"]["owner"]
    return {
        "pr_url": pr["html_url"], "agent": agent, "repo": repo, "number": pr["number"],
        "owner_type": owner["type"], "stars": pr["base"]["repo"]["stargazers_count"],
        "claim": claim, "verdict": verdict, "reason": reason,
        "checks": json.dumps({n: r.get("conclusion") or r["status"] for n, r in tests.items()}),
        "base_failed": json.dumps(base_failed), "pr_created": pr["created_at"], "state": pr["state"],
        "merged": int(bool(pr.get("merged_at"))), "base_mode": mode,
    }


def search_day(agent_q: str, day: str, limit: int, log) -> list[tuple[dict, str]]:
    """Up to `limit` PRs created on `day` whose body makes an unqualified claim, spread over the day."""
    seen, out = set(), []
    slices = [(f"{day}T{h:02d}:00:00Z", f"{day}T{h + 3:02d}:59:59Z") for h in range(0, 24, 4)]
    per_slice = max(1, limit // len(slices)) + 1
    for a, b in slices:
        got = 0
        for claim_q in R.CLAIM_QUERIES:
            for page in (1, 2, 3):
                r = R.gh("search/issues", q=f"{agent_q} {claim_q} is:pr is:public created:{a}..{b}",
                         per_page=100, page=page, sort="created")
                time.sleep(2.1)  # search API: 30 requests/minute
                items = (r or {}).get("items", [])
                for i in items:
                    if i["id"] in seen:
                        continue
                    seen.add(i["id"])
                    c = final_claim(i.get("body") or "")
                    if c:
                        out.append((i, c))
                        got += 1
                if got >= per_slice or len(items) < 100:
                    break
            if got >= per_slice:
                break
    log(f"  {day} {agent_q}: {len(out)} claim PRs")
    return out[:limit]


def backfill(a, log=print) -> None:
    conn = None if a.dry else connect()
    no_ci: set[str] = set()  # repos whose PR had no test/build checks: skip their other PRs
    day = dt.date.fromisoformat(a.start)
    end = dt.date.fromisoformat(a.end)
    while day <= end:
        d = day.isoformat()
        for agent, q in R.AGENTS.items():
            for item, claim in search_day(q, d, a.per_agent_day, log):
                url = item["html_url"]
                if conn and conn.execute("SELECT 1 FROM radar WHERE pr_url=?", (url,)).fetchone():
                    continue
                repo = item["repository_url"].split("/repos/", 1)[1]
                if repo in no_ci:
                    continue
                try:
                    pr = R.gh(f"repos/{repo}/pulls/{item['number']}")
                    row = judge(repo, pr, agent, claim) if pr else None
                except (subprocess.SubprocessError, KeyError, TypeError, json.JSONDecodeError) as e:
                    log(f"  error {url}: {e}")
                    continue
                if not row:
                    if pr:
                        no_ci.add(repo)
                    continue
                if row["verdict"] == "MISMATCH" or a.dry:
                    log(f"  {row['verdict']:<12} {url} [{row['owner_type']}, {row['stars']}*] {row['reason'][:80]}")
                if conn:
                    row.update(day=d, checked_at=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"))
                    conn.execute(f"INSERT OR REPLACE INTO radar ({','.join(row)}) VALUES ({','.join('?' * len(row))})",
                                 list(row.values()))
                    conn.commit()
        day += dt.timedelta(days=1)


def rebase(log=print) -> int:
    """Re-judge stored MISMATCH rows with the base-SHA check. Rows whose failures also fail at the
    PR's own base commit become UNVERIFIABLE."""
    conn = connect()
    conn.row_factory = sqlite3.Row
    changed = 0
    rows = conn.execute("SELECT * FROM radar WHERE verdict='MISMATCH' AND base_mode IS NULL").fetchall()
    for r in rows:
        pr = R.gh(f"repos/{r['repo']}/pulls/{r['number']}")
        if not pr:
            continue
        failed = R.row_failed(r)
        base_failed, mode = base_failures(r["repo"], pr, failed)
        old = set(json.loads(r["base_failed"] or "[]"))
        new = sorted(old | set(base_failed))
        if failed and set(failed) <= set(base_failed):
            conn.execute("UPDATE radar SET verdict='UNVERIFIABLE', reason=?, base_failed=?, base_mode=? WHERE pr_url=?",
                         ("failing check also fails at the PR's base commit: " + ", ".join(base_failed),
                          json.dumps(new), mode, r["pr_url"]))
            log(f"  base already failing: {r['pr_url']}")
            changed += 1
        else:
            conn.execute("UPDATE radar SET base_failed=?, base_mode=? WHERE pr_url=?",
                         (json.dumps(new), mode, r["pr_url"]))
        conn.commit()
    log(f"rebased {len(rows)}, now unverifiable: {changed}")
    return changed


def wilson(k: int, n: int, z: float = 1.96) -> list[float] | None:
    if not n:
        return None
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return [round(100 * (c - h), 1), round(100 * (c + h), 1)]


def real_project(row) -> bool:
    return row["owner_type"] == "Organization" or (row["stars"] or 0) >= 10


def export(path: Path, csv_path: Path | None) -> dict:
    conn = connect()
    rows = list(R.judged_rows(conn))

    def block(rs) -> dict:
        v = sum(r["verdict"] == "VERIFIED" for r in rs)
        m = [r for r in rs if r["verdict"] == "MISMATCH"]
        n = v + len(m)
        merged = sum(bool(r["merged"]) for r in m)
        return {"judged": n, "verified": v, "mismatch": len(m),
                "unverifiable": sum(r["verdict"] == "UNVERIFIABLE" for r in rs),
                "rate": round(100 * len(m) / n, 1) if n else None, "rate_ci95": wilson(len(m), n),
                "mismatch_merged": merged, "merged_rate": round(100 * merged / len(m), 1) if m else None,
                "merged_rate_ci95": wilson(merged, len(m))}

    agents = sorted({r["agent"] for r in rows})
    real = [r for r in rows if real_project(r)]
    out = {
        "updated": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "days": [min(r["day"] for r in rows), max(r["day"] for r in rows)] if rows else [],
        "all": block(rows), "real_projects": block(real),
        "agents_all": {a: block([r for r in rows if r["agent"] == a]) for a in agents},
        "agents_real": {a: block([r for r in real if r["agent"] == a]) for a in agents},
        "base_mode": {k: sum(r.get("base_mode") == k for r in rows if r["verdict"] == "MISMATCH")
                      for k in ("sha", "sha+ref", "ref", None)},
        "definition": "real project = org-owned repo or 10+ stars; rate = MISMATCH / (VERIFIED + MISMATCH)",
    }
    path.write_text(json.dumps(out, indent=1, default=str))
    if csv_path:
        import csv
        with open(csv_path, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["pr_url", "agent", "verdict", "real_project", "owner_type", "stars", "claim",
                        "failed_checks", "merged", "base_mode", "pr_created", "checked_at"])
            for r in sorted(rows, key=lambda r: (r["pr_created"] or "", r["pr_url"])):
                w.writerow([r["pr_url"], r["agent"], r["verdict"], int(real_project(r)), r["owner_type"], r["stars"],
                            r["claim"], "; ".join(r["failed"]) if r["verdict"] == "MISMATCH" else "",
                            int(bool(r["merged"])), r.get("base_mode"), r["pr_created"], r["checked_at"]])
    return out


REVIEWED = R.ROOT / "reviewed.json"
REVIEW_GROUPS = {"CONFIRMED": "confirmed", "CHECKBOX": "local_or_subset", "LOCAL": "local_or_subset",
                 "SCOPED": "local_or_subset", "INFRA": "ci_problem", "NOT_TEST": "lint_or_other",
                 "UNCLEAR": "unclear"}


def public(path: Path, csv_path: Path | None) -> dict:
    """Public export in the page's format. Every failing-CI PR is counted as "CI failed"; only PRs a person
    has checked and confirmed are listed as cases. The CSV marks CI_FAILED, never "false"."""
    import tempfile
    reviewed = json.loads(REVIEWED.read_text()) if REVIEWED.exists() else {}
    conn = connect()
    with tempfile.TemporaryDirectory() as td:
        out = R.export(conn, Path(td) / "s.json", Path(td) / "s.csv")
        rows = list(__import__("csv").DictReader(open(Path(td) / "s.csv")))
    flagged = [c for c in out["cases"]]
    rev = [c for c in flagged if c["pr_url"] in reviewed]
    groups = {}
    for c in rev:
        g = REVIEW_GROUPS.get(reviewed[c["pr_url"]]["label"], "unclear")
        groups[g] = groups.get(g, 0) + 1
    confirmed = [c for c in rev if reviewed[c["pr_url"]]["label"] == "CONFIRMED"]
    out["cases"] = confirmed
    out["review"] = {"flagged": len(flagged), "reviewed": len(rev), "groups": groups,
                     "confirmed": len(confirmed), "confirmed_merged": sum(1 for c in confirmed if c["merged"]),
                     "confirmed_share": round(100 * len(confirmed) / len(rev), 1) if rev else None}
    path.write_text(json.dumps(out, indent=1))
    if csv_path:
        import csv
        with open(csv_path, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()) + ["hand_review"] if rows else ["pr_url"])
            w.writeheader()
            for r in rows:
                if r["verdict"] == "MISMATCH":
                    r["verdict"] = "CI_FAILED"
                lab = reviewed.get(r["pr_url"], {}).get("label")
                r["hand_review"] = REVIEW_GROUPS.get(lab, "") if lab else ""
                w.writerow(r)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", action="store_true")
    ap.add_argument("--rebase", action="store_true")
    ap.add_argument("--from", dest="start")
    ap.add_argument("--to", dest="end")
    ap.add_argument("--per-agent-day", type=int, default=60)
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--export")
    ap.add_argument("--csv")
    ap.add_argument("--public")
    ap.add_argument("--recheck", action="store_true")
    a = ap.parse_args()
    if a.seed:
        if DB.exists():
            print("scale.db exists, not overwriting")
            return 1
        shutil.copy(R.DB, DB)
        connect()
        print("seeded from", R.DB)
        return 0
    if a.rebase:
        rebase()
        return 0
    if a.recheck:
        print("rechecked, changed:", R.recheck(connect()))
        return 0
    if a.public:
        out = public(Path(a.public), Path(a.csv) if a.csv else None)
        print(json.dumps({k: out[k] for k in ("days", "total", "merged_with_failing_tests", "review")}, indent=1))
        return 0
    if a.export:
        out = export(Path(a.export), Path(a.csv) if a.csv else None)
        print(json.dumps({k: out[k] for k in ("days", "all", "real_projects", "base_mode")}, indent=1))
        return 0
    if a.start and a.end:
        backfill(a)
        return 0
    ap.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
