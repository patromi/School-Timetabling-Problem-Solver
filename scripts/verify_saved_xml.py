"""Sprawdza w HSEval plany zapisane przez `experiments.py --save-xml`.

Dla każdego pliku XML porównuje koszt z HSEval z kosztem solvera: zapisywane są
tylko plany wykonalne, a koszt miękki jest w nazwie pliku (`..._obj<koszt>.xml`).

Wymaga obrazu Dockera: `docker build -t khe-validator tools/khe`.

    uv run python scripts/verify_saved_xml.py data/results/lns_optima/xml
"""

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.validator import KHEValidator


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="katalog z plikami XML")
    args = parser.parse_args()
    files = sorted(args.directory.glob("*_obj*.xml"))
    if not files:
        print(f"Brak plików *_obj*.xml w {args.directory}", file=sys.stderr)
        return 1
    validator = KHEValidator(backend="docker")
    bad = 0
    for path in files:
        match = re.search(r"_obj(\d+)$", path.stem)
        if match is None:
            continue
        expected = (0, int(match[1]))
        result = validator.validate_file(path)
        found = (result.infeasibility, result.objective)
        ok = result.is_valid and found == expected
        bad += not ok
        note = "OK" if ok else f"NIEZGODNE {result.error_message or ''}"
        print(f"{path.name}: solver {expected}, HSEval {found} {note}")
    print(f"Zgodne: {len(files) - bad}/{len(files)}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
