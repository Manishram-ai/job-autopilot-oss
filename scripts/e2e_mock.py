"""End-to-end apply test against the local mock ATS with the REAL agent (claude -p + Playwright MCP).

Uses the example profile (Jane Doe), a throwaway data dir and the worker-8 Chrome profile. Touches no real employer.

  uv run python scripts/e2e_mock.py              # Greenhouse-like form, live send to the mock
  uv run python scripts/e2e_mock.py --dry-run    # fill only
  uv run python scripts/e2e_mock.py --route wizard   # Workday-like sign-up + 3-step wizard
  uv run python scripts/e2e_mock.py --route strict   # server rejects once, agent must fix the phone
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "src"))

import yaml  # noqa: E402

import autopilot.config as config  # noqa: E402

config.DATA_DIR = Path(tempfile.mkdtemp(prefix="ap-e2e-"))

from autopilot import db  # noqa: E402
from autopilot.apply import runner  # noqa: E402
from mock_ats import server as mock  # noqa: E402

WORKER = 8


class ExampleSettings:
    def __init__(self):
        load = lambda n: yaml.safe_load((ROOT / "config" / f"{n}.example.yaml").read_text())  # noqa: E731
        self.search = load("search")
        self.search["apply"].update(enabled=True, workers=1, timeout_minutes=15, model="sonnet")
        self.profile = load("profile")
        self.answers = load("answers")
        self.resume = load("resume")

    def section(self, name):
        return self.search.get(name, {})


def _material(job_id: int) -> Path:
    out = config.DATA_DIR / "out" / str(job_id)
    out.mkdir(parents=True, exist_ok=True)
    try:
        from autopilot.tailor import render_base_resume  # built by the tailoring layer
        pdf = Path(render_base_resume())
    except Exception:
        pdf = out / "resume.pdf"
        pdf.write_bytes(b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n")
    (out / "resume.pdf").write_bytes(pdf.read_bytes())
    meta = {
        "job_id": job_id, "resume_pdf": str(out / "resume.pdf"), "cover_letter_pdf": None,
        "cover_letter_text": "Dear Acme team, I have spent five years building payment backends in Go and Python...",
        "resume_text": "Jane Doe, Backend Software Engineer. Acme Payments (2022-present): Go microservices, Kafka. "
                       "DataCo (2019-2022): Python ETL on Airflow.",
        "why_company": "Acme's ledger and payments work is exactly what I have built for five years.",
        "pitch": "Backend engineer who has shipped Go payment services at scale.",
        "highlights": ["Go microservices migration", "Kafka webhook system"], "keywords": ["Go", "Kafka"],
        "claims_used": [], "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    (out / "meta.json").write_text(json.dumps(meta, indent=2))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--route", default="gh", choices=["gh", "strict", "wizard", "closed"])
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    fake = ExampleSettings()
    runner.settings = lambda: fake
    import autopilot.apply.prompt  # noqa: F401
    import autopilot.notify as notify_mod
    notify_mod.settings = lambda: fake
    import autopilot.apply.tools_server  # noqa: F401  (spawned as a subprocess; reads the example profile)

    srv, port = mock.start()
    jid_str = str(int(time.time()))
    url = f"http://127.0.0.1:{port}/{args.route}/{jid_str}"
    conn = db.connect()
    jid, _ = db.upsert_job(conn, url, {"url": url, "source": "e2e", "ats": "workday" if args.route == "wizard" else "greenhouse",
                                       "company": "Acme Corp", "title": "Senior Backend Engineer", "location": "New York, NY",
                                       "description": "Go, Python, Kafka, Postgres. Payments."})
    out = _material(jid)
    db.set_status(conn, jid, "applying", tailored_dir=str(out), score=88, locked_by=f"worker-{WORKER}", locked_at=db.now_ms())
    if args.route == "wizard":
        runner.site_password = lambda host, create=True: ("E2e-Test-Pass!42", True)

    t0 = time.time()
    result = runner.apply_one(jid, WORKER, dry_run=args.dry_run)
    print(json.dumps(result, indent=2))
    job = db.get_job(conn, jid)
    app = conn.execute("SELECT * FROM applications WHERE job_id=?", (jid,)).fetchone()
    print(f"job status: {job['status']} ({job['status_reason']}); application: {app['result']}; {time.time() - t0:.0f}s")
    print(f"mock received: {json.dumps(mock.SUBMISSIONS, indent=2, default=str)[:2000]}")
    if args.route == "wizard":
        print(f"mock accounts: {mock.ACCOUNTS}")
    print(f"run files: {config.DATA_DIR / 'runs'}")
    ok = (job["status"] == ("dry_run" if args.dry_run else "applied")) or (args.route == "closed" and job["status"] == "closed")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
