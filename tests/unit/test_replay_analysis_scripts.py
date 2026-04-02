from __future__ import annotations

from collections import Counter
from pathlib import Path


def test_analyze_near_miss_lanes_script_writes_fixture_report(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    import scripts.analyze_near_miss_lanes as mod

    fixture_path = (
        Path(__file__).resolve().parents[1] / "fixtures" / "high_momentum_replay_fixture.csv"
    )
    output_path = tmp_path / "near_miss_lane_report.md"

    monkeypatch.setattr(
        "sys.argv",
        [
            "analyze_near_miss_lanes.py",
            "--input",
            str(fixture_path),
            "--output",
            str(output_path),
        ],
    )

    mod.main()

    captured = capsys.readouterr()
    text = output_path.read_text(encoding="utf-8")

    assert "Wrote 4 events" in captured.out
    assert "## 2026-04-01" in text
    assert "Lane mix:" in text
    assert "high_momentum_continuation" in text
    assert "pullback_continuation" in text


def test_analyze_high_momentum_validation_script_reports_mode_counts(
    monkeypatch,
    capsys,
) -> None:
    import scripts.analyze_high_momentum_validation as mod

    calls: dict[str, object] = {}

    def fake_build_validation_outputs_sync(**kwargs):
        calls.update(kwargs)
        return [], {"mode_counts": Counter({"same_bar_extreme_flow": 2, "live_break": 1})}

    monkeypatch.setattr(mod, "build_validation_outputs_sync", fake_build_validation_outputs_sync)
    monkeypatch.setattr(
        "sys.argv",
        [
            "analyze_high_momentum_validation.py",
            "--input",
            "tests/fixtures/high_momentum_replay_fixture.csv",
            "--start-date",
            "2026-04-01",
            "--end-date",
            "2026-04-01",
            "--output-csv",
            "tmp/out.csv",
            "--output-md",
            "tmp/out.md",
        ],
    )

    mod.main()

    captured = capsys.readouterr()
    assert str(calls["input_path"]).endswith("tests/fixtures/high_momentum_replay_fixture.csv")
    assert str(calls["output_csv"]).endswith("tmp/out.csv")
    assert str(calls["output_md"]).endswith("tmp/out.md")
    assert calls["start_date"] == "2026-04-01"
    assert calls["end_date"] == "2026-04-01"
    assert "Mode counts: {'same_bar_extreme_flow': 2, 'live_break': 1}" in captured.out
