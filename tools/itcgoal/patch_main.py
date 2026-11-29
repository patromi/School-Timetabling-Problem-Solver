"""Idempotently patch itcgoal sources for standalone XHSTT-2014 benchmarking.

Changes applied to upstream tools/itcgoal/src/stt_heur/stt_heur/:
1. main.cpp:
   - Validate argc >= 5 (<xml> <outXml> <timeLimitSec> <seed>).
   - Trim trailing newline from asctime() inside SolutionGroup Id/Date.
   - Defer attaching soln to solg; if archive has no SolutionGroup, build an
     initial solution via KheGeneralSolve(KheSolnMake(instance, NULL)) with
     config.seed diversifier.
   - Write the resulting <SolutionGroup> cleanly via KheSolnGroupWrite
     (with_reports=false) so instances with empty <Description/> never trigger
     KheArchiveWrite metadata null-pointer bugs.
2. khe/khe_constraint.c:
   - Accept XHSTT-2014 CostFunction names ("Linear", "Quadratic", "Step") in
     addition to legacy XHSTT-2011 names ("Sum", "SumSquares", "SumSteps"), and
     emit XHSTT-2014 names in KheCostFunctionShow().
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

PATCH_MARKER = "/* BENCHMARK_PATCH_APPLIED */"


def patch_main(main_cpp: Path) -> None:
    text = main_cpp.read_text(encoding="utf-8")
    if PATCH_MARKER in text:
        print(f"{main_cpp} already patched")
        return

    text = text.replace("\r\n", "\n")

    # 1. argc check before Config::setParameters
    text, n1 = re.subn(
        r"([ \t]*)Config config;\s*\n\1config\.setParameters\(argc, argv\);",
        (
            r"\1" + PATCH_MARKER + "\n"
            r"\1if (argc < 5) {\n"
            r'\1    fprintf(stderr, "Usage: %s <input.xml> <output_group.xml> <time_limit_s> <seed>\\n", argv[0]);\n'
            r"\1    return 1;\n"
            r"\1}\n"
            r"\1Config config;\n"
            r"\1config.setParameters(argc, argv);"
        ),
        text,
        count=1,
    )
    if n1 != 1:
        raise RuntimeError("Could not patch argc check in main.cpp")

    # 2. Trim trailing newline from asctime() so XML Id has no raw newline
    text, n2 = re.subn(
        r"([ \t]*)char\*\s*timeDesctiption\s*=\s*asctime\(timeinfo\);",
        (
            r"\1char* timeDesctiption = asctime(timeinfo);\n"
            r"\1for (size_t k = strlen(timeDesctiption); k > 0 && "
            r"(timeDesctiption[k - 1] == '\\n' || timeDesctiption[k - 1] == '\\r'); --k) {\n"
            r"\1    timeDesctiption[k - 1] = '\\0';\n"
            r"\1}"
        ),
        text,
        count=1,
    )
    if n2 != 1:
        raise RuntimeError("Could not patch timeDesctiption in main.cpp")

    # 3. Defer creating/attaching soln to solg, and run KheGeneralSolve when archive has no SolutionGroup
    text, n3 = re.subn(
        r"[ \t]*KHE_SOLN soln = KheSolnMake\(instance, solg\);[ \t]*\n",
        "",
        text,
        count=1,
    )
    if n3 != 1:
        raise RuntimeError("Could not remove early KheSolnMake in main.cpp")

    text, n4 = re.subn(
        r"([ \t]*)//soln = KheGeneralSolve\(soln\);\s*\n"
        r"\1//soln = KheParallelSolve\(soln, THREADS, &KheGeneralSolve\);\s*\n"
        r"\1soln = KheSolnGroupSoln\(KheArchiveSolnGroup\(archive, 0\), 0\);",
        (
            r"\1KHE_SOLN soln = NULL;\n"
            r"\1if (KheArchiveSolnGroupCount(archive) > 0 &&\n"
            r"\1    strcmp(KheSolnGroupId(KheArchiveSolnGroup(archive, 0)), solnGroupId) != 0 &&\n"
            r"\1    KheSolnGroupSolnCount(KheArchiveSolnGroup(archive, 0)) > 0) {\n"
            r"\1    soln = KheSolnCopy(KheSolnGroupSoln(KheArchiveSolnGroup(archive, 0), 0));\n"
            r"\1} else {\n"
            r"\1    soln = KheSolnMake(instance, NULL);\n"
            r"\1    KheSolnSetDiversifier(soln, config.seed);\n"
            r"\1    soln = KheGeneralSolve(soln);\n"
            r"\1}"
        ),
        text,
        count=1,
    )
    if n4 != 1:
        raise RuntimeError("Could not patch solution initialization in main.cpp")

    # 4. Write <SolutionGroup> cleanly (safe even when instance MetaData has empty <Description/>)
    text, n5 = re.subn(
        r"([ \t]*)KheSolnGroupAddSoln\(solg, soln\);\s*\n"
        r"(?:\1//[^\n]*\n)*"
        r"\1FILE \*fsol = fopen\(config\.outPrefix, \"w\"\);\s*\n"
        r"\1KheSolnGroupWrite\(solg, true, KmlMakeFile\(fsol, 2, 2\)\);\s*\n"
        r"\1fclose\(fsol\);",
        (
            r"\1KheSolnGroupAddSoln(solg, soln);\n"
            r'\1FILE *fsol = fopen(config.outPrefix, "w");\n'
            r"\1if (fsol == NULL) {\n"
            r'\1    fprintf(stderr, "goal: cannot open output file \\"%s\\"\\n", config.outPrefix);\n'
            r"\1    return 1;\n"
            r"\1}\n"
            r"\1KheSolnGroupWrite(solg, false, KmlMakeFile(fsol, 2, 2));\n"
            r"\1fclose(fsol);"
        ),
        text,
        count=1,
    )
    if n5 != 1:
        raise RuntimeError("Could not patch output writer in main.cpp")

    if "#include <cstring>" not in text and "#include <string.h>" not in text:
        text = text.replace(
            "#include <cstdio>\n", "#include <cstdio>\n#include <cstring>\n", 1
        )

    main_cpp.write_text(text, encoding="utf-8")
    print(f"Patched {main_cpp} successfully")


def patch_constraint_c(constraint_c: Path) -> None:
    text = constraint_c.read_text(encoding="utf-8")
    if PATCH_MARKER in text:
        print(f"{constraint_c} already patched")
        return

    text = text.replace("\r\n", "\n")

    old_parse = """  if( strcmp(text, "SumSteps") == 0 )
    *cf = KHE_SUM_STEPS_COST_FUNCTION;
  else if( strcmp(text, "StepSum") == 0 )
    *cf = KHE_STEP_SUM_COST_FUNCTION;
  else if( strcmp(text, "Sum") == 0 )
    *cf = KHE_SUM_COST_FUNCTION;
  else if( strcmp(text, "SumSquares") == 0 )
    *cf = KHE_SUM_SQUARES_COST_FUNCTION;
  else if( strcmp(text, "SquareSum") == 0 )
    *cf = KHE_SQUARE_SUM_COST_FUNCTION;"""

    new_parse = f"""  {PATCH_MARKER}
  if( strcmp(text, "SumSteps") == 0 )
    *cf = KHE_SUM_STEPS_COST_FUNCTION;
  else if( strcmp(text, "StepSum") == 0 || strcmp(text, "Step") == 0 )
    *cf = KHE_STEP_SUM_COST_FUNCTION;
  else if( strcmp(text, "Sum") == 0 || strcmp(text, "Linear") == 0 )
    *cf = KHE_SUM_COST_FUNCTION;
  else if( strcmp(text, "SumSquares") == 0 || strcmp(text, "Quadratic") == 0 )
    *cf = KHE_SUM_SQUARES_COST_FUNCTION;
  else if( strcmp(text, "SquareSum") == 0 )
    *cf = KHE_SQUARE_SUM_COST_FUNCTION;"""

    if old_parse not in text:
        raise RuntimeError(
            f"Could not find CostFunction parser block in {constraint_c}"
        )
    text = text.replace(old_parse, new_parse, 1)

    old_show = """    case KHE_SUM_STEPS_COST_FUNCTION:\t  return "SumSteps";
    case KHE_STEP_SUM_COST_FUNCTION:\t  return "StepsSum";
    case KHE_SUM_COST_FUNCTION:\t  \t  return "Sum";
    case KHE_SUM_SQUARES_COST_FUNCTION:\t  return "SumSquares";
    case KHE_SQUARE_SUM_COST_FUNCTION:\t  return "SquareSum";"""

    new_show = """    case KHE_SUM_STEPS_COST_FUNCTION:\t  return "Step";
    case KHE_STEP_SUM_COST_FUNCTION:\t  return "Step";
    case KHE_SUM_COST_FUNCTION:\t  \t  return "Linear";
    case KHE_SUM_SQUARES_COST_FUNCTION:\t  return "Quadratic";
    case KHE_SQUARE_SUM_COST_FUNCTION:\t  return "Quadratic";"""

    if old_show not in text:
        raise RuntimeError(
            f"Could not find KheCostFunctionShow block in {constraint_c}"
        )
    text = text.replace(old_show, new_show, 1)

    constraint_c.write_text(text, encoding="utf-8")
    print(f"Patched {constraint_c} successfully")


if __name__ == "__main__":
    main_path = Path(sys.argv[1])
    patch_main(main_path)
    constraint_path = (
        Path(sys.argv[2])
        if len(sys.argv) > 2
        else main_path.parent / "khe" / "khe_constraint.c"
    )
    patch_constraint_c(constraint_path)
