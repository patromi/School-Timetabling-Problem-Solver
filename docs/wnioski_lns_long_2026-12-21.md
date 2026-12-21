# LNS przy długim budżecie i najlepsze wyniki — wnioski (21.12.2026)

Gałąź `issue#107-lns-violation` (009e4b8), job 1208098 (obl2, 15–17.12.2026), skrypt
`scripts/slurm_lns_long.sh`. Dane i analiza szczegółowa: `data/results/lns_long_5M/` (`ANALIZA.md`).

## Co testowaliśmy

Czy LNS random nadal poprawia plan przy 5 mln iteracji. UCB z `configs/tuned.json`, SA, 12 instancji
(bez GR-H1-97), 6 seedów z LNS i 3 bez LNS, 108/108 przebiegów.

## Wnioski

1. **LNS pomaga także przy długim budżecie**: niższa mediana na 8 z 12 instancji, np. FI-PB-98 20 → 0,
   IT-I4-96 57 → 30, GR-P3-10 40 → 15, BR-SA-00 50 → 35. Gorsza na KS-PR-11 i ZA-WD-09 (5 → 6,5).
2. **Optimum (koszt = LB)**: FI-PB-98 w 4 z 6 przebiegów z LNS, IT-I4-96 w 1 z 6.
3. **Długi budżet pomaga w fazie twardej**: FI-PB-98 8/9 i KS-PR-11 9/9 planów wykonalnych (przy 100 tys.
   iteracji 0/30). BR-SM-00 i ZA-LW-09: 0/9.
4. **Na KS-PR-11 LNS nie działa**: ok. 90 tys. wywołań na planie wykonalnym (seed 0), żadne udane.
   `rebuild` pilnuje w trakcie przeszukiwania tylko kolizji. Inne ograniczenia twarde wychodzą dopiero
   na gotowym ułożeniu, a limit to 50 ułożeń. Zmierzone niewykonalne ułożenia: 38% BR-SA-00,
   49% GR-P3-10, 51% GR-PA-08. Dla KS-PR-11 ta przyczyna jest hipotezą.
5. **Harmonogram SA**: na większości instancji koszt miękki spada głównie między 2,5 a 4 mln iteracji.

## Najlepsze wyniki

Minimum ze wszystkich lokalnych wyników po poprawce ewaluatora (PR #90), stan na 21.12.2026.

| instancja | najlepszy | LB | luka | konfiguracja |
|---|---|---|---|---|
| GR-H1-97 | 0 | 0 | 0 | wiele, już przy 100 tys. it. |
| FI-PB-98 | 0 | 0 | 0 | ucb + sa + LNS random, 5 mln, seedy 0, 2, 3, 4 |
| IT-I4-96 | 27 | 27 | 0 | ucb + sa + LNS random, 5 mln, seed 1 |
| GR-PA-08 | 5 | 3 | 2 | ucb + sa + LNS random, 5 mln, seed 1 |
| FI-WP-06 | 3 | 0 | 3 | ucb + sa + LNS random, 5 mln, seed 5 |
| ZA-WD-09 | 4 | 0 | 4 | ucb-discounted + sa-lex, 300 tys., seed 45 |
| GR-P3-10 | 6 | 0 | 6 | ucb + sa + LNS random, 5 mln, seedy 1, 4 |
| FI-MP-06 | 85 | 77 | 8 | ucb + sa + LNS random, 5 mln, seed 1 |
| BR-SA-00 | 28 | 5 | 23 | ucb-discounted + sa-lex, 300 tys., seed 1 |
| BR-SM-00 | 97 | 51 | 46 | ucb-discounted + sa-lex, 5 mln, warm start, seed 29 |
| BR-SN-00 | 154 | 35 | 119 | ucb + sa + LNS random, 5 mln, seed 2 |
| KS-PR-11 | 535 | 0 | 535 | ucb + sa bez LNS, 300 tys., seed 4 |
| ZA-LW-09 | 4 twarde + 102 | 0 | — | random + sa, 100 tys., seed 22 |

Na BR-SM-00 plany wykonalne dał tylko `ucb-discounted` + `sa-lex`. LNS nie był jeszcze łączony
z innym selektorem niż `ucb`.

## Zastrzeżenia

- Tabela pokazuje minima przy różnej liczbie seedów, więc nie służy do porównywania metod.
- W eksperymencie 5 mln wspólne są 3 seedy. Łącznie 22/2/12, Wilcoxon p = 0,918 na koszcie spłaszczonym
  (decydują pary z różnicą w kosztach twardych). Budżet w iteracjach, a LNS wydłuża przebieg o 0–60%.
- Plany z optimum nie mają zapisanego XML, więc nie są sprawdzone w HSEval. Przed użyciem w pracy
  trzeba je odtworzyć z seeda z `--save-xml`.

## Następne kroki

1. Scalić `main` (tam jest `--save-xml`) i powtórzyć FI-PB-98 seed 0 (~13 h) oraz IT-I4-96 seed 1 (~27,5 h),
   potem HSEval. Przed zmianami w `rebuild`, bo te zmienią wyniki dla tych samych seedów.
2. Sprawdzić LNS z `ucb-discounted` + `sa-lex`.
3. Policzyć `--lns violation` (`scripts/slurm_lns_violation.sh`).
4. Odcinać w `rebuild` starty łamiące ograniczenia twarde inne niż kolizje.
5. Porównać LNS i brak LNS przy równym budżecie czasu.

## Stan po przyspieszeniu (21.12.2026, `issue#108-numba-lns`)

- Odbudowa LNS w Numbie (`src/lns_numba.py`): LNS random 12–14× szybciej (BR-SA-00 44,0 → 3,2 s,
  GR-PA-08 74,5 → 6,1 s), koszty bez zmian. Początki przebiegów z jobu 1208098 odtwarzają się krok w krok.
- Koszty 8 planów na 7 instancjach zgodne z HSEval (bez FI-PB-98 i IT-I4-96).
- Powtórka optimów z zapisem planów: `scripts/slurm_lns_optima.sh`, potem `scripts/verify_saved_xml.py`
  (oba na gałęzi `issue#108-numba-lns`). Flaga `--save-xml` nie wymaga już osobnego scalania.
