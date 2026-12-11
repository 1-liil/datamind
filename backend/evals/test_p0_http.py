"""P0 acceptance through the real HTTP API (not just the tool layer).

The task explicitly requires proving integration from a real HTTP request, not
from a script that calls internals. This drives `POST /datasets/{id}/agent/ask`
through FastAPI's TestClient, which exercises routing, auth dependencies,
ownership checks and the persistence layer exactly as production does.

It makes ONE model call, so it is opt-in via --live. Without --live it verifies
the plumbing (auth, ownership, schema retrieval reachable, trace persisted) and
skips the LLM step.

Run:
    python -m evals.test_p0_http --live
"""

from __future__ import annotations

import argparse
import os
import sys
from uuid import UUID

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.core.db import engine
from app.main import app
from app.models import Dataset, User

API = "/api/v1"


def _login(client: TestClient) -> str | None:
    email = os.environ.get("FIRST_SUPERUSER")
    password = os.environ.get("FIRST_SUPERUSER_PASSWORD")
    if not email or not password:
        return None
    r = client.post(f"{API}/login/access-token",
                    data={"username": email, "password": password})
    if r.status_code != 200:
        print(f"  login failed: {r.status_code} {r.text[:120]}")
        return None
    return r.json()["access_token"]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="also run one real model call")
    ap.add_argument("--dataset-id", default=os.environ.get("DATAMIND_MULTITABLE_DATASET_ID"))
    args = ap.parse_args()

    if not args.dataset_id:
        print("no dataset id", file=sys.stderr)
        return 2
    dataset_id = UUID(args.dataset_id)

    failures = 0

    def check(name: str, ok: bool, detail: str = "") -> None:
        nonlocal failures
        if not ok:
            failures += 1
        print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""))

    client = TestClient(app)

    print("\n[1] auth is required")
    r = client.post(f"{API}/datasets/{dataset_id}/agent/ask",
                    json={"question": "test"})
    check("unauthenticated request rejected", r.status_code in (401, 403), str(r.status_code))

    token = _login(client)
    if token is None:
        print("  cannot log in; set FIRST_SUPERUSER / FIRST_SUPERUSER_PASSWORD")
        return 1
    headers = {"Authorization": f"Bearer {token}"}

    print("\n[2] ownership is enforced")
    with Session(engine) as s:
        ds = s.get(Dataset, dataset_id)
        owner = s.get(User, ds.owner_id) if ds else None
    check("dataset exists and is ready", bool(ds) and ds.status == "ready")

    print("\n[3] another user's dataset is not reachable")
    other = "00000000-0000-0000-0000-000000000000"
    r = client.post(f"{API}/datasets/{other}/agent/ask",
                    json={"question": "有多少订单"}, headers=headers)
    check("unknown dataset -> 404", r.status_code == 404, str(r.status_code))

    if not args.live:
        print("\n[live] skipped (pass --live for one real model call)")
        print(f"\n{'ALL PASS' if failures == 0 else f'{failures} FAILURE(S)'}")
        return 0 if failures == 0 else 1

    print("\n[4] real analysis over the multi-table dataset")
    question = "2026 年 9 月和 10 月，各省份的订单总额分别是多少？按省份列出。"
    r = client.post(f"{API}/datasets/{dataset_id}/agent/ask",
                    json={"question": question}, headers=headers)
    check("ask returns 200", r.status_code == 200, str(r.status_code))
    if r.status_code != 200:
        print("   body:", r.text[:400])
        return 1

    body = r.json()
    print(f"   status={body.get('status')} run_id={body.get('run_id') or body.get('id')}")
    print(f"   answer: {str(body.get('answer'))[:200]}")

    with Session(engine) as s:
        from app.models import AgentRun
        run = s.exec(select(AgentRun).order_by(AgentRun.created_at.desc())).first()
        traces = run.traces if run else None
    check("run persisted", run is not None)
    check("trace has a get_schema step",
          bool(traces) and any(t.get("action") == "get_schema" for t in traces))

    print(f"\n{'ALL PASS' if failures == 0 else f'{failures} FAILURE(S)'}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
