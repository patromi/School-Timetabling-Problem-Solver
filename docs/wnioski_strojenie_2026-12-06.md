# Strojenie SA i selektorów metodą Iterated F-race: wnioski (06.12.2026)

Czwarta runda strojenia (issue #93, PR #94 i #95). Zadanie SLURM 1191266 na `obl2`
(commit `ed345f7`, 04.12.2026, 10 h, 250 workerów), etapy `race` i `race_final` skryptu
`scripts/tune_selector.py`. Wyniki: `data/results/tuning_v4/`. Tabele poniżej odtwarza:

```bash
uv run python scripts/analyze_race.py
```

Testu na 13 instancjach (`test4_100`, `test4_300`, `report4`) jeszcze nie było. Wszystko poniżej
pochodzi z 6 instancji strojenia, więc to wnioski o strojeniu, a nie werdykt o selektorach.

## Dlaczego ta runda

Runda 3 (`tuning_v3_hseval`, zadanie 1191121), pierwsza liczona ewaluatorem zgodnym z HSEval
(PR #90), pokazała, że random jest istotnie lepszy od UCB i ucb-lex przy 100k i 300k iteracji
(57,4% planów wykonalnych wobec 42,1% i 46,2% przy 300k). Parametry z rund 1–2 dobierano starym
ewaluatorem, niezgodnym z HSEval na połowie instancji strojenia (GR-PA-08, GR-H1-97, ZA-LW-09), i po
kolei: najpierw SA, potem UCB. Ta runda stroi wszystko od nowa i łącznie.

## Metoda

Iterated F-race (Balaprakash, Birattari i Stützle, 2007; López-Ibáñez i in., 2016), własna
implementacja w `src/frace.py`:

- osobny wyścig dla random, epsilon-greedy i UCB, z tym samym budżetem 3500 przebiegów;
- krok wyścigu to jeden seed na 6 instancjach strojenia (BR-SA-00, FI-WP-06, FI-MP-06, GR-PA-08,
  GR-H1-97, ZA-LW-09), 100k iteracji, seedy od 500;
- od drugiego kroku test Friedmana na rangach kosztu leksykograficznego w blokach (instancja,
  seed); przy p < 0,05 post-hoc Conovera usuwa konfiguracje istotnie gorsze od najlepszej (wzory z
  `aux.friedman` w irace);
- liczba iteracji wynosi 2 + log2(liczba parametrów); każda iteracja dolosowuje konfiguracje wokół
  elity z rozrzutem malejącym o połowę;
- dogrywka (`race_final`): do 3 elit każdego selektora przy 300k iteracji, seedy 550–559, na tych
  samych 6 instancjach;
- perturbacje wyłączone, SA chłodzone przez pozostały budżet (`reheat="remaining"`).

Przestrzeń parametrów:

| Parametr | Zakres | Skala | Selektory |
|---|---|---|---|
| `t0`: temperatura startowa SA (ułamek kosztu startowego) | 1e-4 … 0,1 | log | wszystkie |
| `t_end`: temperatura końcowa SA | 0,01 … 10 | log | wszystkie |
| `epsilon` | 0,01 … 0,5 | log | epsilon-greedy |
| `alpha`: tempo aktualizacji Q | 0,001 … 0,2 | log | epsilon-greedy, UCB |
| `c`: siła eksploracji UCB | 0,001 … 1 | log | UCB |
| `bonus`: premia za nowe najlepsze | 0 … 1 | liniowa | UCB |
| `states` | {2, 6} | kategoria | UCB |
| `reward` | {binary, lex} | kategoria | UCB |
| `idle`: progi stagnacji w stanie UCB | 1500 … 25000 | log | UCB |

## Zwycięzcy (`best_config.json`)

| Selektor | t0 | t_end | Parametry selektora | Ranga w dogrywce | Wykonalne (dogrywka) |
|---|---|---|---|---|---|
| random | 0,00276 | **0,01** | – | 1,875 z 3 | 76,7% |
| epsilon-greedy | 0,0115 | 0,0407 | **epsilon = 0,5**, alpha = 0,024 | 1,842 z 3 | 83,3% |
| UCB | 0,00933 | **0,0101** | **c = 0,00148**, **alpha = 0,00157**, bonus = 0,79, 6 stanów, nagroda lex, idle = 8596 | 1,767 z 3 | 75,0% |

Pogrubione wartości leżą na granicy przeszukanego zakresu albo tuż przy niej.

## Wnioski

### 1. O wyniku decydują parametry SA, a nie parametry selektora

Każda konfiguracja wyścigu przeszła te same 12 bloków startowych (seedy 500 i 501 na 6
instancjach), więc na nich można porównać wszystkie 115–150 konfiguracji selektora, bez
skrzywienia wynikającego z tego, która dłużej przeżyła wyścig. Ranga znormalizowana: 0 to
najlepsza, 1 najgorsza.

| Parametr | Efekt | Spearman (ranga) |
|---|---|---|
| `t_end` | im niższe, tym lepszy koszt: ranga 0,44–0,45 przy 0,01–0,03 wobec 0,69–0,71 przy 3–10. Prawie nie wpływa na wykonalność, więc działa na koszt miękki | ρ = +0,52 … +0,62, p < 1e-9 |
| `t0` | kształt litery U: poniżej 0,001 wykonalność spada do 46–55% (z 64–69% przy 0,003–0,03), powyżej 0,03 ranga znów rośnie | ρ ≈ 0 (efekt nie jest monotoniczny) |
| `epsilon` | im więcej losowości, tym lepiej: wykonalność 45% przy 0,01–0,03 wobec 67% przy 0,3–0,5 | ρ = −0,52, p = 1e-10 |
| `alpha` UCB | im wolniejsze uczenie Q, tym lepiej: ranga 0,43 przy alpha < 0,003 wobec 0,62 przy 0,01–0,03 | ρ = +0,56, p = 1e-10 |
| `c`, `bonus`, `idle` (UCB), `alpha` (eps) | brak istotnego efektu | p ≥ 0,1 |
| `states` | 2 stany: ranga 0,50 i 64,0% wykonalnych; 6 stanów: 0,51 i 64,3% | – |
| `reward` | binary: ranga 0,52 i 65,5%; lex: 0,49 i 63,3% | – |

Z 7 parametrów UCB liczy się tylko `alpha`. Nagroda lex nie daje przewagi: to, że wygrała w
elicie UCB, to szum. Zgadza się to z rundą 3, gdzie ucb-lex był lepszy od ucb tylko w koszcie
przy 100k (p = 0,0025), a przy 300k nie było różnicy.

### 2. Najlepsze ustawienia to te, w których selektor uczy się najmniej

- Epsilon-greedy wybrał epsilon = 0,5, czyli górną granicę zakresu. W połowie wyborów działa jak
  random, a strojenie pcha go jeszcze dalej w tę stronę.
- UCB wybrał alpha ≈ 0,0016 przy optymistycznej inicjalizacji Q = 0,5 (`_OPTIMISTIC_Q`). Przy
  takim alpha Q traci połowę wartości startowej dopiero po ok. 440 wywołaniach. Hipoteza: przez dużą
  część przebiegu najwyższe Q ma heurystyka wywoływana najrzadziej, więc UCB działa jak
  round-robin, czyli bliżej random niż wyboru zachłannego. Małe c pasuje do tego obrazu, bo
  eksplorację daje wtedy optymistyczny start, a nie premia UCB. **Niesprawdzone**: przebiegi
  wyścigu nie zapisują logów wyborów; do sprawdzenia na logach `test4_*` przez
  `scripts/analyze_ucb_states.py`.

### 3. Krajobraz parametrów jest płaski

W każdej iteracji istotny jest prawie tylko pierwszy test Friedmana; potem p wynosi zwykle 0,2–0,9.
Ostatnie iteracje kończyły się bez eliminacji, z dużą liczbą ocalałych:

| Selektor | Iteracje | Konfiguracji | Przebiegów | Ocalali w ostatniej iteracji |
|---|---|---|---|---|
| random | 3 | 150 | 3342 | 43 z 43 |
| epsilon-greedy | 4 | 132 | 3492 | 22 z 29 |
| UCB | 5 | 115 | 3432 | 18 z 18 |

Elita to więc „konfiguracja z niskim `t_end` i umiarkowanym `t0`”, a nie wyraźnie najlepszy
punkt. Dla epsilon-greedy i UCB dogrywka przy 300k wybrała inną konfigurację niż wyścig przy 100k,
a różnice rang między trzema elitami selektora wynoszą 0,1–0,4.

### 4. Dogrywka: epsilon-greedy przed random, UCB bez istotnej różnicy

Zwycięzcy trzech selektorów na tych samych 60 blokach (6 instancji × 10 seedów, 300k iteracji):

| Selektor | Ranga | Wykonalne | Mediana kosztu miękkiego (plany wykonalne) |
|---|---|---|---|
| random | 2,24 | 46/60 | 68,5 |
| epsilon-greedy | **1,75** | **50/60** | **53** |
| UCB | 2,01 | 45/60 | 58 |

Friedman p = 0,012; epsilon-greedy względem random: Wilcoxon p = 0,005; UCB względem random:
p = 0,12. Przewaga epsilon-greedy pochodzi z FI-WP-06 i GR-PA-08 (10/10 planów wykonalnych wobec
8/10 u random i niższy koszt miękki). Na BR-SA-00, FI-MP-06 i GR-H1-97 wszystkie trzy selektory
mają 10/10.

**To nie jest jeszcze wynik do pracy.** Każdego zwycięzcę wybrano jako najlepszego z trzech
właśnie na tych blokach (klątwa zwycięzcy), a to tylko 6 instancji. Werdykt da `test4_*` na 13
instancjach i nowych seedach (600–649 i 600–629).

### 5. ZA-LW-09 nie ma żadnego wykonalnego planu

W żadnym z ok. 10 tys. przebiegów wyścigu ani w dogrywce przy 300k ZA-LW-09 nie dał planu
wykonalnego. Zostaje mediana 24–34 naruszeń twardych przy ok. 560 na starcie. W rundzie 2 ta
instancja miała 87% planów wykonalnych, ale liczonych ewaluatorem sprzed PR #90. W strojeniu
różnicuje więc konfiguracje tylko liczbą pozostałych naruszeń twardych i nie mówi nic o samej
wykonalności.

Wykonalność w całym wyścigu (wszystkie konfiguracje, 100k):

| Selektor | BR-SA-00 | FI-MP-06 | FI-WP-06 | GR-H1-97 | GR-PA-08 | ZA-LW-09 |
|---|---|---|---|---|---|---|
| random | 97% | 87% | 58% | 70% | 51% | 0% |
| epsilon-greedy | 67% | 87% | 65% | 82% | 58% | 0% |
| UCB | 93% | 86% | 64% | 89% | 55% | 0% |

## Wniosek do pracy (wstępny, przed testem)

Po łącznym strojeniu przy równym budżecie wynik zależy od harmonogramu SA, przede wszystkim od
niskiej temperatury końcowej, a nie od parametrów uczenia selektora. Na tej puli 8 heurystyk
ręcznych najlepiej działają ustawienia bliskie losowej selekcji: epsilon-greedy z epsilon = 0,5
albo UCB z bardzo wolnym uczeniem Q. Jeśli test na 13 instancjach to potwierdzi, dla Etapu 7
oznacza to, że heurystyki od LLM-a muszą wnieść do puli nowe rodzaje ruchów, bo lepszy wybór z
obecnej puli niewiele zmienia.

## Otwarte kwestie

- **Test na 13 instancjach** na obecnych zwycięzcach:
  `TUNE_V4=1 TUNE_STAGES="test4_100 test4_300 report4" sbatch -A inz_school_tt -w obl2 --export=ALL scripts/slurm_tune_selector.sh`.
- **Hipoteza round-robinu w UCB**: udziały wywołań heurystyk w czasie na logach `test4_*`
  (`scripts/analyze_ucb_states.py`).
- **Granice zakresu**: `t_end` (0,01), `epsilon` (0,5) i `alpha` UCB (0,001) leżą na granicy.
  Ewentualny wyścig z szerszymi zakresami (`t_end` od 1e-3, `epsilon` do 1, bo epsilon = 1 to
  random, `alpha` od 1e-4) ma sens dopiero po teście.
- **ZA-LW-09**: sprawdzić, czy jakakolwiek konfiguracja przy dłuższym budżecie osiąga plan
  wykonalny, czy instancja jest poza zasięgiem obecnej puli heurystyk.
- Parametry z rund 1–3 w `experiments.py` (`TUNED_SA_T0`, `t_end = 1`) pochodzą ze strojenia
  starym ewaluatorem; po teście zaktualizować domyślne ustawienia i CLAUDE.md.

## Odtworzenie

```bash
TUNE_V4=1 TUNE_STAGES="race race_final" sbatch -A inz_school_tt -w obl2 --export=ALL \
    scripts/slurm_tune_selector.sh
uv run python scripts/analyze_race.py data/results/tuning_v4
```
