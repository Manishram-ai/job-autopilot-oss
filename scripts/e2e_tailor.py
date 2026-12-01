"""Real scoring + tailoring run (uses your Claude subscription) on the example resume, in a throwaway home.

  uv run python scripts/e2e_tailor.py
Prints the score, where the PDFs are, and any claims sent to pending. Never touches config/ or data/.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
HOME = Path(tempfile.mkdtemp(prefix="ap-e2e-tailor-"))
(HOME / "config").mkdir()
for name in ("search", "profile", "resume", "claims", "answers"):
    shutil.copyfile(REPO / "config" / f"{name}.example.yaml", HOME / "config" / f"{name}.yaml")
for d in ("prompts", "templates", "playbooks"):
    os.symlink(REPO / d, HOME / d)
os.environ["AP_HOME"] = str(HOME)
os.environ["AP_DATA"] = str(HOME / "data")
sys.path.insert(0, str(REPO / "src"))

from autopilot import db  # noqa: E402
from autopilot.tailor import score_candidates, tailor_matched  # noqa: E402

JD = """Senior Backend Engineer, Payments Platform - Northwind Pay (New York, NY or Remote US)

Northwind Pay moves $40B a year for 20,000 small businesses. The Payments Platform team owns the ledger, payouts and
the webhook system our partners build on.

What you'll do
- Design and run high-throughput Go services for money movement, with strong correctness guarantees (idempotency,
  exactly-once processing, double-entry ledgers).
- Own event-driven pipelines on Kafka and Postgres; improve p99 latency and reliability of partner-facing APIs.
- Lead technical design reviews, mentor engineers, and take part in on-call.

What we're looking for
- 5+ years building backend systems in Go, Java or Python.
- Deep experience with distributed systems, Kafka (or similar), and relational databases (Postgres).
- Payments, fintech or ledger experience strongly preferred.
- Experience with AWS, Kubernetes and Terraform.
- Nice to have: Rust, gRPC, PCI-DSS exposure.

We sponsor visas. Salary range $190,000 - $240,000 + equity."""


def main() -> int:
    conn = db.connect()
    url = "https://boards.greenhouse.io/northwindpay/jobs/7012345"
    jid, _ = db.upsert_job(conn, url, {"url": url, "source": "e2e", "ats": "greenhouse", "company": "Northwind Pay",
                                       "title": "Senior Backend Engineer, Payments Platform",
                                       "location": "New York, NY or Remote US", "description": JD,
                                       "posted_at": int(time.time() * 1000), "posted_precision": "exact"})
    db.set_status(conn, jid, "candidate")
    t0 = time.time()
    print("score:", score_candidates(conn, limit=1), f"{time.time() - t0:.0f}s")
    job = db.get_job(conn, jid)
    print(f"status={job['status']} score={job['score']}")
    print(json.dumps(json.loads(job["score_json"] or "{}"), indent=2)[:2500])
    if job["status"] != "matched":
        return 1
    t1 = time.time()
    print("tailor:", tailor_matched(conn, limit=1), f"{time.time() - t1:.0f}s")
    job = db.get_job(conn, jid)
    print(f"status={job['status']} reason={job['status_reason']} dir={job['tailored_dir']}")
    if job["tailored_dir"]:
        meta = json.loads((Path(job["tailored_dir"]) / "meta.json").read_text())
        print(json.dumps({k: meta[k] for k in ("why_company", "pitch", "highlights", "claims_used")}, indent=2))
        print("\n--- cover letter ---\n" + (meta.get("cover_letter_text") or ""))
    print("\n--- claims.yaml ---\n" + (HOME / "config" / "claims.yaml").read_text())
    print(f"home: {HOME}")
    return 0 if job["status"] == "tailored" else 1


if __name__ == "__main__":
    raise SystemExit(main())
