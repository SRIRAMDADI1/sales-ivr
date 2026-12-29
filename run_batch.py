from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path

from sales_ivr.config import resolve_path
from sales_ivr.fixtures.loader import build_initial_state, list_fixtures, load_session_fixture
from sales_ivr.models import IVRState
from sales_ivr.orchestrator import run_session
from sales_ivr.runtime import get_config, set_config_path


def _coerce_state(result: IVRState | dict) -> IVRState:
    if isinstance(result, IVRState):
        return result
    return IVRState.model_validate(result)


EXPECTATIONS = Path(__file__).resolve().parent / "evals.json"


def score(run: dict, expected: dict) -> list[str]:
    """Differences between one run and what its fixture should produce."""

    wrong = [
        f"{key}: expected {want}, got {run.get(key)}"
        for key, want in expected.items()
        if key != "factors" and run.get(key) != want
    ]
    if "factors" in expected:
        # Exact match, so a rating fact the caller never stated counts as a failure.
        factors = {k: v for k, v in (run.get("factors") or {}).items() if k != "state"}
        if factors != expected["factors"]:
            wrong.append(f"factors: expected {expected['factors']}, got {factors}")
    return wrong


def run_batch(
    fixtures: list[Path],
    reports_dir: Path,
    *,
    experiment: str | None = None,
) -> dict:
    reports_dir.mkdir(parents=True, exist_ok=True)
    runs = []
    for fixture_path in fixtures:
        session = load_session_fixture(fixture_path)
        started = datetime.now(UTC)
        result = _coerce_state(run_session(build_initial_state(session)))
        ended = datetime.now(UTC)
        quote_monthly = (
            result.session.quote.quote_amount_monthly if result.session.quote else None
        )
        runs.append(
            {
                "fixture": fixture_path.name,
                "session_id": result.session.session_id,
                "status": result.session.status.value,
                "intent": result.session.intent.value,
                "product_id": result.session.selected_product_id,
                "quote_amount_monthly": quote_monthly,
                "factors": (
                    result.session.quote.collected_factors if result.session.quote else None
                ),
                "handoff_queue": (
                    result.session.handoff.recommended_queue.value
                    if result.session.handoff
                    else None
                ),
                "llm_calls": len(result.llm_usage),
                "total_tokens": sum(u.total_tokens for u in result.llm_usage),
                "audit_nodes": [e.node.value for e in result.audit_trail],
                "duration_ms": int((ended - started).total_seconds() * 1000),
                "experiment": experiment,
            }
        )

    report = {
        "generated_at": datetime.now(UTC).isoformat(),
        "run_count": len(runs),
        "experiment": experiment,
        "runs": runs,
    }
    out_path = reports_dir / f"run_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}.json"
    out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    report["report_path"] = str(out_path)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Replay IVR session fixtures")
    parser.add_argument("--config", type=Path, default=Path("config.yaml"))
    parser.add_argument("--count", type=int, default=0, help="Limit fixtures (0 = all)")
    parser.add_argument(
        "--experiment",
        default=None,
        help="Optional experiment tag written into the batch report",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Score results against evals.json and exit 1 on any mismatch (calls Azure)",
    )
    args = parser.parse_args()

    config_path = args.config
    if not config_path.exists():
        config_path = Path(__file__).resolve().parent / "config.yaml"
    set_config_path(config_path)
    config = get_config()
    fixtures_dir = resolve_path(config, config.paths.fixtures_dir)
    fixtures = list_fixtures(fixtures_dir)
    if args.count > 0:
        fixtures = fixtures[: args.count]

    report = run_batch(fixtures, Path("reports"), experiment=args.experiment)
    print(json.dumps(report, indent=2))
    if args.check:
        expectations = json.loads(EXPECTATIONS.read_text(encoding="utf-8"))
        failures = 0
        for run in report["runs"]:
            wrong = score(run, expectations.get(run["fixture"], {}))
            failures += bool(wrong)
            print(f"{'FAIL' if wrong else 'ok  '} {run['fixture']} {'; '.join(wrong)}")
        print(f"{len(report['runs']) - failures}/{len(report['runs'])} fixtures match")
        raise SystemExit(1 if failures else 0)


if __name__ == "__main__":
    main()
