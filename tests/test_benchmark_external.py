"""Unit tests for external XHSTT benchmarking, baselines fetching, and reporting."""

from __future__ import annotations

import csv
import subprocess
import sys
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import benchmark_external as be  # noqa: E402
import fetch_xhstt_baselines as fxb  # noqa: E402
import plot_external_per_instance as pep  # noqa: E402
import report_external_benchmark as reb  # noqa: E402
from src.validator import HSEvalResult, KHEValidator  # noqa: E402

SAMPLE_ARCHIVE = (
    "<HighSchoolTimetableArchive>"
    "<Instances>"
    '<Instance Id="TEST-01"><MetaData><Name>Test</Name></MetaData></Instance>'
    "</Instances>"
    "</HighSchoolTimetableArchive>"
)


def test_fetch_baselines_splice_and_evaluate_zip(tmp_path: Path) -> None:
    zip_path = tmp_path / "Archive.zip"
    multi_group_xml = (
        "<HighSchoolTimetableArchive>"
        "<Instances>"
        '<Instance Id="TEST-01"><MetaData><Name>Test</Name></MetaData></Instance>'
        "</Instances>"
        "<SolutionGroups>"
        '<SolutionGroup Id="OldSolver"><Solution Reference="TEST-01"/></SolutionGroup>'
        '<SolutionGroup Id="Sequence-basedHH">'
        '<Solution Reference="TEST-01"/></SolutionGroup>'
        "</SolutionGroups>"
        "</HighSchoolTimetableArchive>"
    )
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("TEST-01.xml", multi_group_xml)

    captured_xmls: list[str] = []
    mock_val = MagicMock(spec=KHEValidator)

    def _fake_validate(xml_text: str) -> HSEvalResult:
        captured_xmls.append(xml_text)
        return HSEvalResult(
            is_valid=True, infeasibility=0, objective=12, instance_id="TEST-01"
        )

    mock_val.validate_xml_string.side_effect = _fake_validate
    rows = fxb.evaluate_zip_baselines(
        zip_path,
        SAMPLE_ARCHIVE,
        mock_val,
        [("Sequence-basedHH", "Sequence-basedHH", "Archive.zip", "Paper")],
    )
    assert len(rows) == 1
    assert rows[0].solver == "Sequence-basedHH"
    assert rows[0].objective == 12
    assert rows[0].feasible is True
    assert len(captured_xmls) == 1
    assert 'Id="Sequence-basedHH"' in captured_xmls[0]
    assert 'Id="OldSolver"' not in captured_xmls[0]


def test_parse_internal_solver_and_commands(tmp_path: Path) -> None:
    assert be.parse_internal_solver("ours-ucb") == ("ucb", "sa")
    assert be.parse_internal_solver("ours-ucb-preproc") == ("ucb-preprocessing", "sa")
    assert be.parse_internal_solver("ours-random@lahc") == ("random", "lahc")
    assert be.parse_internal_solver("khe") is None
    assert be.parse_internal_solver("goal") is None

    khe_cmd = be.build_khe_command(Path("/bin/khe"), tmp_path / "inst.xml", 30.0)
    assert "ps_soln_group=KHE25" in khe_cmd
    assert "ps_threads=1" in khe_cmd
    assert "ps_make=1000" in khe_cmd
    assert "ps_time_limit=30.00" in khe_cmd

    khe_single_cmd = be.build_khe_command(
        Path("/bin/khe"), tmp_path / "inst.xml", 30.0, single=True
    )
    assert "ps_make=1" in khe_single_cmd

    goal_cmd = be.build_goal_command(
        Path("/bin/goal"), tmp_path / "inst.xml", tmp_path / "grp.xml", 12.6, 7
    )
    assert goal_cmd[-2:] == ["13", "7"]


def test_resolve_internal_config_uses_tuned_and_pr92() -> None:
    tuned = be._load_tuned_config(None)
    assert tuned is not None and "ucb" in tuned

    sel, _pool, acc, idle, reward, perturb, bonus = be._resolve_internal_config(
        "ucb", "sa", 10.0, object(), tuned
    )
    assert sel.c == pytest.approx(tuned["ucb"]["c"])
    assert sel.alpha == pytest.approx(tuned["ucb"]["alpha"])
    assert acc._t0_factor == pytest.approx(tuned["ucb"]["t0"])
    assert acc._t_end == pytest.approx(tuned["ucb"]["t_end"])
    assert idle == int(tuned["ucb"]["idle"])
    assert reward == tuned["ucb"]["reward"]
    assert perturb is bool(tuned["ucb"]["perturb"])
    assert bonus == pytest.approx(tuned["ucb"]["bonus"])

    sel_d, _pool_d, acc_d, _idle_d, reward_d, _perturb_d, _bonus_d = (
        be._resolve_internal_config("ucb-discounted", "sa-lex", 10.0, object(), tuned)
    )
    assert type(sel_d).__name__ == "DiscountedUCBSelector"
    assert type(acc_d).__name__ == "LexicographicSAAcceptance"
    assert reward_d is None
    assert be._load_tuned_config("none") is None


def test_splice_solution_group_validation() -> None:
    spliced = be.splice_solution_group(
        SAMPLE_ARCHIVE,
        '<?xml version="1.0"?><SolutionGroup Id="GOAL"><MetaData/></SolutionGroup>',
    )
    assert '<SolutionGroups><SolutionGroup Id="GOAL">' in spliced
    assert spliced.endswith("</HighSchoolTimetableArchive>")

    with pytest.raises(ValueError, match="SolutionGroup"):
        be.splice_solution_group(SAMPLE_ARCHIVE, "<NoGroup/>")


def test_resume_pending_jobs(tmp_path: Path) -> None:
    csv_path = tmp_path / "bench.csv"
    row = be.BenchmarkRow(
        instance_id="TEST-01",
        solver="ours-ucb",
        selector="ucb",
        acceptance="sa",
        seed=0,
        infeasibility_after=0,
        objective_after=5,
        feasible=True,
        elapsed_s=1.2,
        iterations_done=100,
        valid=True,
        infeasibility_internal=0,
        objective_internal=5,
    )
    be._append_csv(row, csv_path)
    jobs = [
        ("TEST-01", "ours-ucb", 0),
        ("TEST-01", "ours-ucb", 1),
        ("TEST-01", "khe", 0),
    ]
    resumed = be.pending_jobs(jobs, csv_path, resume=True)
    assert resumed == [("TEST-01", "ours-ucb", 1), ("TEST-01", "khe", 0)]

    fresh = be.pending_jobs(jobs, csv_path, resume=False)
    assert fresh == jobs
    assert not csv_path.exists()


def test_run_khe_and_goal_jobs_mocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive_path = tmp_path / "archive.xml"
    archive_path.write_text(SAMPLE_ARCHIVE, encoding="utf-8")
    soln_dir = tmp_path / "solns"
    cfg = be.BenchConfig(
        archive=archive_path,
        time_limit=2.0,
        khe_bin=Path("/usr/bin/khe"),
        goal_bin=Path("/usr/bin/goal"),
        construct="greedy",
        log_dir=None,
        soln_dir=soln_dir,
    )
    validator = MagicMock(spec=KHEValidator)
    validator.validate_xml_string.return_value = HSEvalResult(
        is_valid=True, infeasibility=0, objective=42, instance_id="TEST-01"
    )

    def _fake_khe_run(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        grp = '<SolutionGroup Id="KHE25"><Solution/></SolutionGroup>'
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=be.splice_solution_group(SAMPLE_ARCHIVE, grp),
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", _fake_khe_run)
    khe_row = be.run_khe_job("TEST-01", "khe", 0, cfg, validator)
    assert khe_row.valid is True
    assert khe_row.objective_after == 42
    assert (soln_dir / "TEST-01_khe_seed00.xml").is_file()

    def _fake_goal_run(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        grp_arg = cmd[-3]
        grp = '<SolutionGroup Id="GOAL"><Solution/></SolutionGroup>'
        if grp_arg.startswith("/mnt/") and sys.platform.startswith("win"):
            drive = grp_arg[5].upper()
            rest = grp_arg[6:].replace("/", "\\")
            Path(f"{drive}:{rest}").write_text(grp, encoding="utf-8")
        else:
            Path(grp_arg).write_text(grp, encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_goal_run)
    goal_row = be.run_goal_job("TEST-01", "goal", 3, cfg, validator)
    assert goal_row.valid is True
    assert goal_row.objective_after == 42
    assert (soln_dir / "TEST-01_goal_seed03.xml").is_file()


def _write_sample_live_and_baselines(live_csv: Path, base_csv: Path) -> None:
    rows = [
        (
            "BR-SA-00",
            "ours-ucb",
            "ucb",
            "sa",
            0,
            0,
            10,
            True,
            5.0,
            1000,
            True,
            0,
            10,
            "",
        ),
        ("BR-SA-00", "ours-ucb", "ucb", "sa", 1, 0, 8, True, 5.0, 1050, True, 0, 8, ""),
        (
            "BR-SA-00",
            "ours-random",
            "random",
            "sa",
            0,
            2,
            20,
            False,
            5.0,
            950,
            True,
            2,
            20,
            "",
        ),
        (
            "BR-SA-00",
            "ours-random",
            "random",
            "sa",
            1,
            1,
            15,
            False,
            5.0,
            960,
            True,
            1,
            15,
            "",
        ),
        ("BR-SA-00", "khe", "khe", "khe25", 0, 0, 12, True, 5.1, 0, True, -1, -1, ""),
        ("BR-SA-00", "khe", "khe", "khe25", 1, 0, 12, True, 5.1, 0, True, -1, -1, ""),
        (
            "ZA-WD-09",
            "ours-ucb",
            "ucb",
            "sa",
            0,
            15,
            50,
            False,
            5.0,
            800,
            True,
            15,
            50,
            "",
        ),
        (
            "ZA-WD-09",
            "ours-random",
            "random",
            "sa",
            0,
            22,
            60,
            False,
            5.0,
            810,
            True,
            22,
            60,
            "",
        ),
        ("ZA-WD-09", "khe", "khe", "khe25", 0, 4, 0, False, 5.1, 0, True, -1, -1, ""),
    ]
    with live_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "instance_id",
                "solver",
                "selector",
                "acceptance",
                "seed",
                "infeasibility_after",
                "objective_after",
                "feasible",
                "elapsed_s",
                "iterations_done",
                "valid",
                "infeasibility_internal",
                "objective_internal",
                "notes",
            ]
        )
        w.writerows(rows)

    fxb.write_baselines_csv(
        [
            fxb.BaselineRow("BR-SA-00", "GOAL-UFOP-2016", 0, 5, True, "zip", "paper"),
            fxb.BaselineRow("BR-SA-00", "Twente-Best", 0, 5, True, "overview", "best"),
            fxb.BaselineRow("ZA-WD-09", "GOAL-UFOP-2016", 0, 0, True, "zip", "paper"),
            fxb.BaselineRow("ZA-WD-09", "Twente-Best", 0, 0, True, "overview", "best"),
        ],
        base_csv,
    )


def test_report_external_benchmark_generation(tmp_path: Path) -> None:
    live_csv = tmp_path / "live.csv"
    base_csv = tmp_path / "baselines.csv"
    out_dir = tmp_path / "report"
    _write_sample_live_and_baselines(live_csv, base_csv)

    scores, times, totals = reb.load_live_csv(live_csv)
    baselines = reb.load_baselines_csv(base_csv)
    stats = reb.compute_group_stats(scores, times, totals)
    ranks = reb.average_ranks_by_instance(
        stats, ["BR-SA-00"], ["ours-ucb", "ours-random", "khe"]
    )
    assert ranks["ours-ucb"] == 1.0
    assert ranks["khe"] == 2.0
    assert ranks["ours-random"] == 3.0

    out_dir.mkdir()
    reb.write_summary_md(stats, scores, baselines, out_dir / "summary.md")
    reb.write_summary_csv(stats, out_dir / "external_summary.csv")
    reb.plot_hard_comparison(scores, out_dir / "external_hard_comparison.png")
    reb.plot_overview(stats, out_dir / "external_overview.png")

    summary_text = (out_dir / "summary.md").read_text(encoding="utf-8")
    assert "ours-ucb vs ours-random" in summary_text
    assert "GOAL-UFOP-2016" in summary_text
    assert (out_dir / "external_summary.csv").is_file()
    assert (out_dir / "external_hard_comparison.png").is_file()
    assert (out_dir / "external_hard_comparison.pdf").is_file()
    assert (out_dir / "external_overview.png").is_file()
    assert (out_dir / "external_overview.pdf").is_file()


def test_plot_external_per_instance_and_scorecard(tmp_path: Path) -> None:
    live_csv = tmp_path / "live.csv"
    base_csv = tmp_path / "baselines.csv"
    out_dir = tmp_path / "per_instance"
    _write_sample_live_and_baselines(live_csv, base_csv)

    scores, times, totals = reb.load_live_csv(live_csv)
    baselines = reb.load_baselines_csv(base_csv)
    stats = reb.compute_group_stats(scores, times, totals)
    solvers = reb.order_solvers(s for _, s in totals)
    colors = reb.solver_colors(solvers)

    br_files = pep.plot_instance_external(
        "BR-SA-00",
        solvers,
        scores,
        baselines,
        colors,
        out_dir / "BR-SA-00_external",
        fmt="both",
        dpi=120,
    )
    assert len(br_files) == 2
    assert (out_dir / "BR-SA-00_external.png").is_file()
    assert (out_dir / "BR-SA-00_external.pdf").is_file()

    mat_files = pep.plot_scorecard_matrix(
        ["BR-SA-00", "ZA-WD-09"],
        solvers,
        stats,
        baselines,
        out_dir / "per_instance_scorecard",
        fmt="both",
        dpi=120,
    )
    assert len(mat_files) == 2
    assert (out_dir / "per_instance_scorecard.png").is_file()
    assert (out_dir / "per_instance_scorecard.pdf").is_file()
