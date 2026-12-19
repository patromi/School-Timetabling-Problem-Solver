# GOAL Solver (ITC-2011 / XHSTT)

Konfiguracja budowania zewnętrznego solvera **GOAL** (`georgehgfonseca/itcgoal`, Fonseca et al.) na platformie Linux / WSL2.

## Budowanie

```bash
make -C tools/itcgoal build
```

Polecenie automatycznie:

1. Klonuje płytko (`--depth 1`) repozytorium `georgehgfonseca/itcgoal` do `tools/itcgoal/src/` (ignorowane w Gicie).
2. Nakłada poprawkę `patch_main.py` na `main.cpp` i `khe_constraint.c` (obsługa `Linear`/`Quadratic`/`Step`, generacja startowa przez `KheGeneralSolve`, oraz zapis `<SolutionGroup>` przez `KheSolnGroupWrite` odporny na puste `<Description/>`).
3. Kompiluje od zera źródła C dołączonego KHE oraz kod C++ GOAL (`tools/itcgoal/bin/goal`), używając lekkiego wrappera `expat_shim` (`dlopen("libexpat.so.1")`) bez potrzeby instalowania `libexpat1-dev`.

## Użycie

```bash
./tools/itcgoal/bin/goal <input_single_instance.xml> <output_group.xml> <time_limit_s> <seed>
```
