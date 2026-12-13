"""Exercise evidence freshness through the trade-alert gate, without network I/O."""

import json
import tempfile
import unittest
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from unittest.mock import patch

from src.notifications.alert_gate import filter_validated
from src.services import strategy_health_service, walk_forward_service


class WalkForwardFreshnessTest(unittest.TestCase):
    def test_artifact_freshness_at_alert_gate(self):
        sid = "brief_rs_leader_v1"
        signal = {"strategy_id": sid}
        now = datetime(2026, 12, 4, 12, tzinfo=timezone.utc).timestamp()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            read = partial(walk_forward_service.load, directory=root, now=now)
            evidence = partial(strategy_health_service.evidence_for_strategy,
                               ledger_path=str(root / "empty.jsonl"))
            for overrides, expected in [
                ({}, True),
                ({"oldest_input_end": "2026-11-26"}, True),
                ({"oldest_input_end": "2026-11-25"}, False),
                ({"as_of": "2025-12-04", "oldest_input_end": "2025-12-04",
                  "newest_input_end": "2025-12-04"}, False),
                ({"newest_input_end": "2026-12-05"}, False),
                ({"oldest_input_end": None}, False),
                ({"as_of": "invalid"}, False),
                ({"computed_at": now - 9 * 86400}, False),
                ({"schema_version": 1}, False),
                ({"point_in_time_universe": False}, False),
                ({"trades": 99}, False),
                ({"evidence": {"grade": "VALIDATED"}}, False),
            ]:
                with self.subTest(overrides=overrides):
                    report = {
                        "strategy_id": sid, "schema_version": walk_forward_service.SCHEMA_VERSION,
                        "point_in_time_universe": True, "trades": 100,
                        "evidence": {"grade": "VALIDATED", "strategy_id": sid,
                                     "actionable": True, "sample_size": 100,
                                     "out_of_sample_count": 100}, "computed_at": now,
                        "as_of": "2026-12-03", "oldest_input_end": "2026-12-03",
                        "newest_input_end": "2026-12-03", **overrides,
                    }
                    (root / f"{sid}.json").write_text(json.dumps(report))
                    with patch.object(walk_forward_service, "load", read), patch.object(
                        strategy_health_service, "evidence_for_strategy", evidence
                    ):
                        kept, withheld = filter_validated([signal])
                    self.assertEqual(kept, [signal] if expected else [])
                    self.assertEqual(withheld, {} if expected else {"NO_BACKTEST": 1})
