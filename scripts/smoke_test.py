"""Smoke test against a running DocMind stack: upload, cited answer, cache hit, isolation, invalidation.

Run it after `docker compose up -d --build`, with a working LLM key in `.env`:

    python scripts/smoke_test.py                       # http://localhost:8000
    python scripts/smoke_test.py --base-url http://127.0.0.1:8000

Every run registers two new organizations with random emails. Prints PASS/FAIL per check and exits with
code 1 if any check fails.
"""

import argparse
import secrets
import sys
import tempfile
import time
import uuid
from pathlib import Path

import httpx

PASSWORD = f"smoke-{secrets.token_urlsafe(12)}-7"  # random per run (needs a letter and a digit)
QUESTION = "At what pressure does the Zorblax-7 valve open?"
FACT = "The Zorblax-7 valve opens at 42 kPa."
DOCUMENT = f"""# Zorblax-7 Valve Datasheet

## Operation
{FACT} Below that pressure it stays fully closed.

## Maintenance
Inspect the valve seat every six months and replace the gasket when it shows cracks.
"""
JOB_TIMEOUT_S = 180
HTTP_TIMEOUT_S = 180  # an answer from the LLM can take a while


class Failed(Exception):
    """A step the remaining checks depend on did not work."""


class SmokeTest:
    """Runs the checks in order and remembers whether any failed."""

    def __init__(self, base_url: str) -> None:
        self.http = httpx.Client(base_url=base_url.rstrip("/"), timeout=HTTP_TIMEOUT_S)
        self.failures = 0

    # ---------- reporting ----------

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        if ok:
            print(f"PASS  {name}")
        else:
            self.failures += 1
            print(f"FAIL  {name}" + (f": {detail}" if detail else ""))
        return ok

    # ---------- API helpers ----------

    def _json(self, resp: httpx.Response, what: str) -> dict:
        if resp.is_error:
            raise Failed(f"{what} returned {resp.status_code}: {resp.text[:300]}")
        return resp.json()

    def register(self, label: str) -> dict[str, str]:
        email = f"smoke-{label.lower()}-{uuid.uuid4().hex[:10]}@docmind.example"
        body = {
            "tenant_name": f"Smoke {label} {uuid.uuid4().hex[:6]}",
            "full_name": f"Smoke {label}",
            "email": email,
            "password": PASSWORD,
        }
        token = self._json(self.http.post("/api/auth/register", json=body), f"register {label}")[
            "access_token"
        ]
        return {"Authorization": f"Bearer {token}"}

    def upload(self, headers: dict[str, str], path: Path) -> dict:
        with path.open("rb") as f:
            resp = self.http.post(
                "/api/documents", files=[("files", (path.name, f, "text/markdown"))], headers=headers
            )
        (job,) = self._json(resp, "upload")["jobs"]
        return job

    def wait_for_job(self, headers: dict[str, str], job_id: str) -> dict:
        deadline = time.monotonic() + JOB_TIMEOUT_S
        while True:
            job = self._json(self.http.get(f"/api/jobs/{job_id}", headers=headers), "job status")
            if job["status"] in ("done", "failed") or time.monotonic() > deadline:
                return job
            time.sleep(1)

    def ask(self, headers: dict[str, str]) -> dict:
        body = {"session_id": uuid.uuid4().hex, "message": QUESTION}  # a new session every time
        return self._json(self.http.post("/api/ask", json=body, headers=headers), "ask")

    # ---------- the checks ----------

    def run(self) -> int:
        health = self.http.get("/health")
        if not self.check("stack is healthy", health.status_code == 200, f"/health said {health.text[:200]}"):
            return 1
        try:
            self._run_checks()
        except Failed as exc:
            self.check("smoke test could not continue", False, str(exc))
        except httpx.HTTPError as exc:
            self.check("smoke test could not continue", False, f"{type(exc).__name__}: {exc}")
        return 1 if self.failures else 0

    def _run_checks(self) -> None:
        # 1. tenant A and a document with a unique fact
        tenant_a = self.register("A")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "zorblax-7-datasheet.md"
            path.write_text(DOCUMENT, encoding="utf-8")
            job = self.upload(tenant_a, path)

        # 2. indexed, then answered from it with a citation
        finished = self.wait_for_job(tenant_a, job["job_id"])
        if not self.check("upload is indexed", finished["status"] == "done", f"job ended as {finished}"):
            raise Failed("the document was not indexed")
        first = self.ask(tenant_a)
        self.check(
            'answer contains "42" and cites a source',
            "42" in first["answer"] and bool(first["cited"]),
            f"cited={first['cited']}, answer={first['answer'][:200]!r}",
        )

        # 3. the same question in a new session comes from the semantic cache
        second = self.ask(tenant_a)
        self.check(
            "same question in a new session is cached",
            second["cached"] is True,
            f"cached={second['cached']} (the first answer is cached only if all its citations were valid: "
            f"cited={first['cited']}, invalid={first['invalid_citations']})",
        )
        timings = (first["timings"].get("total_ms"), second["timings"].get("total_ms"))
        print(f"      first answer {timings[0]} ms, cached answer {timings[1]} ms")

        # 4. isolation: tenant B can't get tenant A's fact, from search or from the cache
        other = self.ask(self.register("B"))
        self.check(
            "tenant B does not see tenant A's document",
            "42" not in other["answer"] and other["cached"] is False,
            f"cached={other['cached']}, answer={other['answer'][:200]!r}",
        )

        # 5. deleting the document drops tenant A's cached answers
        deleted = self.http.delete(f"/api/documents/{job['document_id']}", headers=tenant_a)
        if not self.check("tenant A's document is deleted", deleted.status_code == 204, deleted.text[:200]):
            return
        after = self.ask(tenant_a)
        self.check(
            "deleting the document invalidates the cache",
            after["cached"] is False,
            f"cached={after['cached']}",
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--base-url", default="http://localhost:8000", help="the gateway (default: %(default)s)"
    )
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):  # answers may contain characters a Windows console can't print
        sys.stdout.reconfigure(errors="replace")
    print(f"DocMind smoke test against {args.base_url}")
    try:
        return SmokeTest(args.base_url).run()
    except httpx.HTTPError as exc:
        print(f"FAIL  gateway is reachable: {type(exc).__name__}: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
