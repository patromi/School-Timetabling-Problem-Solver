"""KHE / HSEval validator module for XHSTT timetable solutions.

Wraps Kingston's HSEval (KHE suite) to evaluate XHSTT solutions against
official competition rules (Ground Truth reference).
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from src.model import Solution, SolutionGroup
from src.xml_writer import render_archive_with_solution_groups


@dataclass(frozen=True)
class HSEvalResult:
    """Outcome of HSEval validation for an XHSTT instance solution."""

    is_valid: bool
    infeasibility: int
    objective: int
    instance_id: str = ""
    solution_group_id: str = ""
    raw_output: str = ""
    error_message: str | None = None
    # Constraint Id -> cost HSEval charges it, summed over all its points
    # (a point can be listed more than once; see `_parse_report`).
    constraint_costs: dict[str, int] = field(default_factory=dict)

    @property
    def is_feasible(self) -> bool:
        """True if the solution satisfies all hard (Required) constraints."""
        return self.is_valid and self.infeasibility == 0

    @property
    def total_cost_lex(self) -> tuple[int, int]:
        """Lexicographic pair (infeasibility, objective)."""
        return (self.infeasibility, self.objective)


def _to_wsl_path(path: Path) -> str:
    """Converts a Windows Path to a WSL /mnt/<drive>/... path."""
    abs_path = path.resolve()
    drive = abs_path.drive.rstrip(":").lower()
    posix_tail = abs_path.as_posix().split(":", 1)[-1]
    return f"/mnt/{drive}{posix_tail}"


class KHEValidator:
    """Validator for XHSTT solutions using KHE's hseval."""

    def __init__(
        self,
        hseval_path: str | Path | None = None,
        backend: Literal["auto", "local", "wsl", "docker"] = "auto",
        docker_image: str = "khe-validator",
    ) -> None:
        self.backend = backend
        self.docker_image = docker_image
        self.repo_root = Path(__file__).resolve().parent.parent

        if hseval_path is not None:
            self.hseval_path = Path(hseval_path)
        else:
            self.hseval_path = self._discover_hseval_binary()

    def _discover_hseval_binary(self) -> Path:
        """Searches for compiled hseval binary in standard repo locations."""
        env_path = os.environ.get("KHE_HSEVAL_PATH")
        if env_path:
            return Path(env_path)

        candidates = [
            self.repo_root / "tools" / "khe" / "bin" / "hseval",
            self.repo_root / "tools" / "khe" / "bin" / "hseval.exe",
            self.repo_root
            / "tools"
            / "khe"
            / "khe-2025_12_04"
            / "src_hseval"
            / "hseval.cgi",
            self.repo_root
            / "downloads"
            / "khe"
            / "khe-2025_12_04"
            / "src_hseval"
            / "hseval.cgi",
        ]
        for candidate in candidates:
            if candidate.is_file():
                return candidate

        which_hseval = shutil.which("hseval")
        if which_hseval:
            return Path(which_hseval)

        # Default fallback path
        return self.repo_root / "tools" / "khe" / "bin" / "hseval"

    def _determine_effective_backend(self) -> str:
        if self.backend != "auto":
            return self.backend

        is_windows = sys.platform.startswith("win")

        if not is_windows:
            if self.hseval_path.is_file() and os.access(self.hseval_path, os.X_OK):
                return "local"
            return "docker" if shutil.which("docker") else "local"

        # On Windows:
        if self.hseval_path.suffix.lower() == ".exe" and self.hseval_path.is_file():
            return "local"

        if shutil.which("wsl") and self.hseval_path.is_file():
            return "wsl"

        if shutil.which("docker"):
            return "docker"

        return "wsl"

    def validate_file(self, xml_path: str | Path) -> HSEvalResult:
        """Runs HSEval on an XHSTT archive file with solutions."""
        target_path = Path(xml_path).resolve()
        if not target_path.exists():
            return HSEvalResult(
                is_valid=False,
                infeasibility=-1,
                objective=-1,
                error_message=f"File not found: {target_path}",
            )

        backend = self._determine_effective_backend()
        try:
            if backend == "local":
                cmd = [str(self.hseval_path), *_REPORT_ARGS, str(target_path)]
                res = subprocess.run(cmd, capture_output=True, text=True, check=False)
            elif backend == "wsl":
                wsl_bin = _to_wsl_path(self.hseval_path)
                wsl_xml = _to_wsl_path(target_path)
                cmd = ["wsl", wsl_bin, *_REPORT_ARGS, wsl_xml]
                res = subprocess.run(cmd, capture_output=True, text=True, check=False)
            elif backend == "docker":
                # Mount directory of file into container
                folder = target_path.parent
                file_name = target_path.name
                cmd = [
                    "docker",
                    "run",
                    "--rm",
                    "-v",
                    f"{folder}:/workspace",
                    self.docker_image,
                    *_REPORT_ARGS,
                    f"/workspace/{file_name}",
                ]
                res = subprocess.run(cmd, capture_output=True, text=True, check=False)
            else:
                return HSEvalResult(
                    is_valid=False,
                    infeasibility=-1,
                    objective=-1,
                    error_message=f"Unsupported backend: {backend}",
                )

            return self._parse_hseval_output(res.stdout, res.stderr, res.returncode)

        except Exception as exc:
            return HSEvalResult(
                is_valid=False,
                infeasibility=-1,
                objective=-1,
                error_message=f"Execution error ({backend}): {exc}",
            )

    def validate_xml_string(self, xml_text: str) -> HSEvalResult:
        """Validates in-memory XML string by writing it to a temporary file."""
        tmp_dir = self.repo_root / ".tmp_val"
        tmp_dir.mkdir(exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            suffix="_soln.xml",
            dir=tmp_dir,
            delete=False,
        ) as tmp_file:
            tmp_file.write(xml_text)
            tmp_path = Path(tmp_file.name)

        try:
            return self.validate_file(tmp_path)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    def validate_solution(
        self,
        archive_xml: str,
        solution: Solution,
        group_id: str = "HSEvalValidationGroup",
    ) -> HSEvalResult:
        """Wraps a Solution into an XHSTT archive and validates it."""
        group = SolutionGroup(id=group_id, solutions=[solution])
        full_xml = render_archive_with_solution_groups(archive_xml, [group])
        return self.validate_xml_string(full_xml)

    def _parse_hseval_output(
        self, stdout: str, stderr: str, returncode: int
    ) -> HSEvalResult:
        combined = (stdout + "\n" + stderr).strip()
        report = _parse_report(stdout)
        if report is not None:
            return HSEvalResult(raw_output=combined, **report)
        return HSEvalResult(
            is_valid=False,
            infeasibility=-1,
            objective=-1,
            raw_output=combined,
            error_message=stderr.strip()
            or (f"Process exited with code {returncode}" if returncode else None)
            or "Could not parse HSEval report output.",
        )


# `hseval -c op:report` writes the archive back with a <Report> per solution:
# exact InfeasibilityValue/ObjectiveValue and the cost of every constraint
# at every point. The tabular `-tc` mode used before prints the objective in
# a fixed 5-digit field, so any objective above 99999 came back as 99999
# (NL-KP-03: 259421), and `-r` fails in HSEval 2.14 ("cannot write report
# for writable placeholder soln").
_REPORT_ARGS = ("-c", "op:report", "constraints:")


def _parse_report(stdout: str) -> dict | None:  # type: ignore[type-arg]
    """Fields of HSEvalResult for the first solution in HSEval's report, or
    None when there is no report (HSEval found an error in the file -- it
    then says why on stderr)."""
    start = stdout.find("<HighSchoolTimetableArchive")  # skip CGI headers
    if start < 0:
        return None
    try:
        root = ET.fromstring(stdout[start:])
    except ET.ParseError:
        return None
    for group in root.iterfind("SolutionGroups/SolutionGroup"):
        for solution in group.iterfind("Solution"):
            report = solution.find("Report")
            if report is None:
                continue
            costs: dict[str, int] = {}
            for section in ("Resources", "Events", "EventGroups"):
                for point in report.iterfind(f"{section}/*"):
                    for c in point.iterfind("Constraint"):
                        ref = c.attrib["Reference"]
                        costs[ref] = costs.get(ref, 0) + int(c.findtext("Cost", "0"))
            return {
                "is_valid": True,
                "infeasibility": int(report.findtext("InfeasibilityValue", "0")),
                "objective": int(report.findtext("ObjectiveValue", "0")),
                "instance_id": solution.attrib.get("Reference", ""),
                "solution_group_id": group.attrib.get("Id", ""),
                "constraint_costs": costs,
            }
    return None


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Validate XHSTT solution using official KHE HSEval"
    )
    parser.add_argument("xml_file", help="Path to solution XML file")
    parser.add_argument(
        "output_report",
        nargs="?",
        default=None,
        help="Optional path to save report output",
    )
    parser.add_argument(
        "--hseval-path",
        "--khe-path",
        dest="hseval_path",
        default=None,
        help="Custom path to hseval binary (default: tools/khe/bin/hseval)",
    )
    parser.add_argument(
        "--backend",
        choices=["auto", "local", "wsl", "docker"],
        default="auto",
        help="Execution backend to run hseval",
    )

    args = parser.parse_args()

    validator = KHEValidator(hseval_path=args.hseval_path, backend=args.backend)
    result = validator.validate_file(args.xml_file)

    if args.output_report:
        Path(args.output_report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.output_report).write_text(result.raw_output, encoding="utf-8")

    print("=" * 60)
    print(" HSEval Validation Report")
    print("=" * 60)
    print(f"File:          {args.xml_file}")
    print(f"Valid:         {'YES' if result.is_valid else 'NO'}")
    if result.is_valid:
        print(f"Instance:      {result.instance_id}")
        print(f"Infeasibility: {result.infeasibility} (hard constraints)")
        print(f"Objective:     {result.objective} (soft constraints)")
        feasible_str = "YES (0 hard violations)" if result.is_feasible else "NO"
        print(f"Feasible:      {feasible_str}")
    else:
        print(f"Error:         {result.error_message}")
    if args.output_report:
        print(f"Report saved:  {args.output_report}")
    print("=" * 60)

    if not result.is_valid:
        sys.exit(1)


if __name__ == "__main__":
    main()
