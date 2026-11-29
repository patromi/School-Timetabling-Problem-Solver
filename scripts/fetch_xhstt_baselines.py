#!/usr/bin/env python
"""Fetch small Twente XHSTT-2014 reference solution archives and verify with HSEval.

Downloads ~2 MB total (cached in tools/baselines_cache/):
- GOAL-UFOP_2016-12-08.zip (~727 KB): Fonseca et al. (GOAL-UFOP 2016) solutions
- Sequence-basedHH.zip (~1.29 MB): Kheiri & Keedwell (Sequence-based HH) +
  Kingston's KHE_2014-05-06 reference solutions

Each SolutionGroup is spliced onto the canonical instance from
data/xhstt2014/XHSTT-2014.xml and evaluated via HSEval (tools/khe/bin/hseval) so
all reference scores share the exact same evaluator and instance definitions.
Also includes the published XHSTT-2014 Best Known and Lower Bound (LB) values
from Twente's overview page.
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.validator import KHEValidator  # noqa: E402
from src.xml_writer import extract_instance_archive  # noqa: E402

DEFAULT_ARCHIVE = REPO_ROOT / "data" / "xhstt2014" / "XHSTT-2014.xml"
DEFAULT_CACHE_DIR = REPO_ROOT / "tools" / "baselines_cache"
DEFAULT_OUTPUT = REPO_ROOT / "benchmarks" / "xhstt2014_baselines.csv"

ARCHIVE_URLS = {
    "GOAL-UFOP_2016-12-08.zip": (
        "https://www.utwente.nl/en/eemcs/dmmp/hstt/archives/XHSTT-2014/"
        "GOAL-UFOP_2016-12-08.zip"
    ),
    "Sequence-basedHH.zip": (
        "https://www.utwente.nl/en/eemcs/dmmp/hstt/archives/XHSTT-2014/"
        "Sequence-basedHH.zip"
    ),
}

# Published Twente XHSTT-2014 overview values:
# instance_id -> (best_inf, best_obj, lb_inf, lb_obj)
TWENTE_OVERVIEW: dict[str, tuple[int, int, int, int]] = {
    "AU-BG-98": (0, 126, 0, 0),
    "AU-SA-96": (0, 0, 0, 0),
    "AU-TE-99": (0, 20, 0, 20),
    "BR-SA-00": (0, 5, 0, 5),
    "BR-SM-00": (0, 51, 0, 51),
    "BR-SN-00": (0, 35, 0, 35),
    "DK-FG-12": (0, 1020, 0, 412),
    "DK-HG-12": (12, 2330, 7, 0),
    "DK-VG-09": (2, 2323, 2, 0),
    "ES-SS-08": (0, 335, 0, 335),
    "FI-PB-98": (0, 0, 0, 0),
    "FI-WP-06": (0, 0, 0, 0),
    "FI-MP-06": (0, 77, 0, 77),
    "GR-H1-97": (0, 0, 0, 0),
    "GR-P3-10": (0, 0, 0, 0),
    "GR-PA-08": (0, 3, 0, 3),
    "IT-I4-96": (0, 27, 0, 27),
    "KS-PR-11": (0, 0, 0, 0),
    "NL-KP-03": (0, 102, 0, 0),
    "NL-KP-05": (0, 399, 0, 89),
    "NL-KP-09": (0, 665, 0, 180),
    "UK-SP-06": (2, 802, 0, 0),
    "US-WS-09": (0, 101, 0, 101),
    "ZA-LW-09": (0, 0, 0, 0),
    "ZA-WD-09": (0, 0, 0, 0),
}

_INSTANCE_ID_RE = re.compile(r'<Instance\s+Id="([^"]+)"')
_SOLN_GROUP_RE = re.compile(
    r'<SolutionGroup\s+Id="([^"]+)"[^>]*>.*?</SolutionGroup>',
    re.DOTALL,
)


@dataclass(frozen=True)
class BaselineRow:
    instance_id: str
    solver: str
    infeasibility: int
    objective: int
    feasible: bool
    source: str
    notes: str


def ensure_cached_zip(cache_dir: Path, filename: str, url: str) -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True)
    target = cache_dir / filename
    if target.is_file() and target.stat().st_size > 0:
        return target
    print(f"Pobieranie {url} -> {target}...")
    urllib.request.urlretrieve(url, target)
    return target


def splice_solution_group(instance_xml: str, group_xml: str) -> str:
    return instance_xml.replace(
        "</HighSchoolTimetableArchive>",
        f"<SolutionGroups>{group_xml}</SolutionGroups></HighSchoolTimetableArchive>",
    )


def evaluate_zip_baselines(
    zip_path: Path,
    archive_xml: str,
    validator: KHEValidator,
    solver_rules: list[tuple[str, str, str, str]],
) -> list[BaselineRow]:
    """Evaluate matching SolutionGroups inside a Twente archive zip via HSEval.

    solver_rules: list of (solver_label, id_prefix, source, notes).
    """
    rows: list[BaselineRow] = []
    with zipfile.ZipFile(zip_path) as zf:
        xml_names = sorted(n for n in zf.namelist() if n.endswith(".xml"))
        for name in xml_names:
            text = zf.read(name).decode("utf-8-sig", errors="replace")
            inst_match = _INSTANCE_ID_RE.search(text)
            if inst_match is None:
                continue
            instance_id = inst_match.group(1)
            canonical_inst_xml = extract_instance_archive(archive_xml, instance_id)
            groups = _SOLN_GROUP_RE.findall(text)
            full_groups = [m.group(0) for m in _SOLN_GROUP_RE.finditer(text)]
            for solver_label, id_prefix, source, notes in solver_rules:
                matched = [
                    grp
                    for gid, grp in zip(groups, full_groups, strict=True)
                    if gid.startswith(id_prefix)
                ]
                if not matched:
                    continue
                res = validator.validate_xml_string(
                    splice_solution_group(canonical_inst_xml, matched[0])
                )
                if res.is_valid:
                    rows.append(
                        BaselineRow(
                            instance_id=instance_id,
                            solver=solver_label,
                            infeasibility=res.infeasibility,
                            objective=res.objective,
                            feasible=res.is_feasible,
                            source=source,
                            notes=notes,
                        )
                    )
    return rows


def overview_rows() -> list[BaselineRow]:
    rows: list[BaselineRow] = []
    for instance_id, (b_inf, b_obj, lb_inf, lb_obj) in sorted(TWENTE_OVERVIEW.items()):
        rows.append(
            BaselineRow(
                instance_id=instance_id,
                solver="Twente-Best",
                infeasibility=b_inf,
                objective=b_obj,
                feasible=b_inf == 0,
                source="XHSTT-2014 overview.html",
                notes="Best known solution reported on UTWENTE archive",
            )
        )
        rows.append(
            BaselineRow(
                instance_id=instance_id,
                solver="Twente-LB",
                infeasibility=lb_inf,
                objective=lb_obj,
                feasible=lb_inf == 0,
                source="XHSTT-2014 overview.html",
                notes="Best known lower bound reported on UTWENTE archive",
            )
        )
    return rows


def write_baselines_csv(rows: list[BaselineRow], output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    ordered = sorted(rows, key=lambda r: (r.instance_id, r.solver))
    with output.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(
            [
                "instance_id",
                "solver",
                "infeasibility",
                "objective",
                "feasible",
                "source",
                "notes",
            ]
        )
        for r in ordered:
            writer.writerow(
                [
                    r.instance_id,
                    r.solver,
                    r.infeasibility,
                    r.objective,
                    str(r.feasible).lower(),
                    r.source,
                    r.notes,
                ]
            )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Pobiera i weryfikuje w HSEval referencyjne wyniki XHSTT-2014."
    )
    parser.add_argument("--archive", type=Path, default=DEFAULT_ARCHIVE)
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()

    archive_xml = args.archive.read_text(encoding="utf-8-sig")
    validator = KHEValidator()

    goal_zip = ensure_cached_zip(
        args.cache_dir,
        "GOAL-UFOP_2016-12-08.zip",
        ARCHIVE_URLS["GOAL-UFOP_2016-12-08.zip"],
    )
    seq_zip = ensure_cached_zip(
        args.cache_dir,
        "Sequence-basedHH.zip",
        ARCHIVE_URLS["Sequence-basedHH.zip"],
    )

    all_rows: list[BaselineRow] = []
    all_rows.extend(
        evaluate_zip_baselines(
            goal_zip,
            archive_xml,
            validator,
            [
                (
                    "GOAL-UFOP-2016",
                    "GOAL",
                    "GOAL-UFOP_2016-12-08.zip",
                    "Published SA+ILS+IP reference solution (Fonseca et al. 2016)",
                )
            ],
        )
    )
    all_rows.extend(
        evaluate_zip_baselines(
            seq_zip,
            archive_xml,
            validator,
            [
                (
                    "Sequence-basedHH",
                    "Sequence-basedHH",
                    "Sequence-basedHH.zip",
                    "Published selection hyper-heuristic (Kheiri & Keedwell 2015)",
                ),
                (
                    "KHE14-ref",
                    "JeffKingston_KHE_2014-05-06",
                    "Sequence-basedHH.zip",
                    "Published KHE 2014 reference solution",
                ),
            ],
        )
    )
    all_rows.extend(overview_rows())
    write_baselines_csv(all_rows, args.output)
    print(f"Zapisano {len(all_rows)} rekordow referencyjnych do: {args.output}")


if __name__ == "__main__":
    main()
