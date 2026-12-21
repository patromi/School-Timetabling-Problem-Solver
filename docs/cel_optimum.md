# Cel: optimum (LB) na 13 instancjach XHSTT z pomocą LLM

**Status:** cel ustalony 07.12.2026. Najlepsze znane wyniki pochodzą ze strony projektu XHSTT
i są zapisane w `data/xhstt2014/best_known.csv`.

## 1. Cel

Na każdej z 13 instancji w zakresie pracy dojść do **znanego optimum**: zero naruszeń twardych
i koszt miękki równy dolnemu ograniczeniu (LB). Chcemy przy tym pokazać, że heurystyki generowane
przez LLM to przybliżają, co mierzymy ablacją: ten sam solver bez LLM-a, przy równym budżecie.

Optimum ma dwie postaci:

- **(0, 0)** na 7 instancjach, gdzie optimum ma koszt miękki 0: FI-PB-98, FI-WP-06, GR-H1-97,
  GR-P3-10, KS-PR-11, ZA-LW-09, ZA-WD-09;
- **(0, LB)** na 6 instancjach, gdzie udowodnione minimum kosztu miękkiego jest większe od zera:
  BR-SA-00 (5), BR-SM-00 (51), BR-SN-00 (35), FI-MP-06 (77), GR-PA-08 (3), IT-I4-96 (27).
  Planu (0, 0) tam nie ma, więc celem jest wyrównanie optimum.

Pobicie strony na tych instancjach jest niemożliwe, bo rekord równa się LB. Mierzymy więc, **na ilu
instancjach dochodzimy do optimum** i **jak bardzo zmniejszamy lukę**.

## 2. Punkt wyjścia

Dane: finałowy test strojenia (test4, `data/results/tuning_v4/`), najlepszy wynik spośród
selektorów random, epsilon-greedy i ucb (lex), 300 tys. iteracji, 30 seedów. Liczono przed
naprawą `kempe_chain_move` z PR #92, więc stan odświeży porównanie
`scripts/slurm_compare_ucb_variants.sh`.

| Instancja | Optimum | Nasz najlepszy | Luka | Grupa |
|---|---|---|---|---|
| GR-H1-97 | (0, 0) | (0, 0) | 0 | osiągnięte |
| GR-PA-08 | (0, 3) | (0, 12) | 9 | blisko |
| FI-MP-06 | (0, 77) | (0, 110) | 33 | blisko |
| FI-WP-06 | (0, 0) | (0, 34) | 34 | blisko |
| BR-SA-00 | (0, 5) | (0, 46) | 41 | blisko |
| GR-P3-10 | (0, 0) | (0, 63) | 63 | średnio |
| FI-PB-98 | (0, 0) | (0, 116) | 116 | średnio |
| IT-I4-96 | (0, 27) | (0, 173) | 146 | średnio |
| BR-SN-00 | (0, 35) | (0, 233) | 198 | średnio |
| KS-PR-11 | (0, 0) | (0, 981) | 981 | daleko |
| BR-SM-00 | (0, 51) | (4, 127) | brak planu wykonalnego | najpierw twarde |
| ZA-LW-09 | (0, 0) | (2, 192) | brak planu wykonalnego | najpierw twarde |
| ZA-WD-09 | (0, 0) | (39, 213) | brak planu wykonalnego | najpierw twarde |

**Dziś: 1 z 13 instancji na optimum, 10 z 13 z planem wykonalnym.**

## 3. Miary

- **Główna:** liczba instancji, na których co najmniej jeden przebieg osiąga optimum,
  oraz odsetek przebiegów na optimum.
- **Luka:** `koszt miękki − LB` (dla planów wykonalnych), średnia i najlepsza po seedach.
- **Wykonalność:** odsetek przebiegów z zerem naruszeń twardych, osobno dla trzech instancji z grupy
  „najpierw twarde”.
- **Czas do celu:** iteracja i czas, w których przebieg pierwszy raz osiąga dany próg
  (wykonalność, luka ≤ 10%, optimum). To pokazuje, czy LLM przyspiesza drogę, nawet jeśli obie
  wersje kończą tak samo.
- **Wkład LLM-a:** LLM vs bez LLM, test Wilcoxona na parach (instancja, seed) i McNemar dla
  osiągnięcia optimum. Czas LLM raportujemy osobno i nie liczymy go do budżetu.

## 4. Dźwignie

Kolejność wynika z tego, co najtaniej sprawdzić i co prawdopodobnie daje najwięcej.

### D1: dłuższe budżety
Optima z literatury powstają w godzinach obliczeń, a nasze 300 tys. iteracji to minuty. Najpierw
trzeba zmierzyć, jak luka maleje z budżetem (300 tys., 1 mln, 3 mln iteracji albo 1 h na
przebieg) bez LLM-a. Bez tego nie wiadomo, czy brakuje mocniejszych ruchów, czy po prostu czasu.

### D2: LLM nastawiony na koszt miękki
- **Wyzwalacz:** generator odpala się przy stagnacji (`idle × LLM_TRIGGER`). Dostrojony solver długo
  sam znajduje poprawy, więc przy krótkich budżetach LLM może się nie odpalić. Wyzwalacz trzeba
  dobrać do długich budżetów i sprawdzić, ile wywołań faktycznie się odbywa.
- **Diagnostyka w stanie wykonalnym:** prompt powinien wskazywać ograniczenie miękkie o największym
  koszcie i konkretne zasoby lub zdarzenia, które go łamią. Wariant rag wybiera dziś w stanie
  wykonalnym tylko `diversification.md` / `soft_improvement.md`, czyli ogólne porady.
- **Pliki `kb/` per typ ograniczenia miękkiego** występującego na tych instancjach (np.
  LimitIdleTimes, ClusterBusyTimes, SpreadEvents, PreferTimes, LimitBusyTimes). Najpierw trzeba
  zmierzyć, które typy dominują w koszcie miękkim na każdej instancji (krok 1 w punkcie 6).
- **Ocena heurystyki w kroku 4:** dziś test skuteczności sprawdza poprawę względem stanu wejściowego.
  W stanie bliskim optimum trzeba testować na planach wykonalnych o niskim koszcie, bo inaczej
  przejdą heurystyki, które pomagają tylko na początku przebiegu.

### D3: wykonalność na BR-SM-00, ZA-LW-09, ZA-WD-09
Najpierw zero naruszeń twardych, bez tego nie ma walki o koszt miękki. Trzeba sprawdzić, które
ograniczenia twarde zostają (np. przy ZA-WD-09 zostaje 39 naruszeń), i nakierować na nie LLM
w trybie heurystyki naprawczej. Wariant rag ma na to pliki `kb/` dla ograniczeń twardych.

### D4: restarty i intensyfikacja przy końcu
Na przykład restart od najlepszego rozwiązania z ponownym podgrzaniem SA przy długiej stagnacji,
a nowe heurystyki LLM wchodzą w tych punktach synchronizacji (zgodnie z architekturą). Najpierw
sprawdzić, czy D1 pokazuje plateau.

### D5 (opcja, wymaga decyzji): podproblemy dokładne
Metody, które w literaturze osiągają optima XHSTT, to często matheurystyki: fix-and-optimize i LNS
z programowaniem całkowitoliczbowym na małym podproblemie. Wymagałoby to dodatkowej zależności
(solver ILP/CP) i odejścia od zasady minimalnych zależności z CLAUDE.md, więc trzeba to osobno
uzgodnić. Wariant pośredni bez nowych zależności: LLM generuje heurystykę, która dokładnie
przeszukuje mały podproblem, np. wszystkie przesunięcia 2–3 zdarzeń jednego zasobu.

## 5. Eksperymenty

| Id | Co | Konfiguracje | Instancje × seedy | Budżet |
|---|---|---|---|---|
| E-OPT0 | rozkład kosztu na typy ograniczeń w najlepszych planach | bez LLM, dostrojone | 13 × wyniki istniejące | — |
| E-OPT1 | luka a budżet | ucb (lex), bez LLM | 13 × 10 | 300 tys. / 1 mln / 3 mln it |
| E-OPT2 | wkład LLM-a | ucb (lex): bez LLM vs LLM b vs LLM rag | 13 × 10 | budżet z E-OPT1, przy którym luka przestaje maleć |
| E-OPT3 | wykonalność | jak E-OPT2, tylko grupa „najpierw twarde” | 3 × 20 | jak E-OPT2 |
| E-OPT4 | najlepsza konfiguracja, długo | zwycięzca E-OPT2 | instancje bez optimum × 30 | 1–4 h na przebieg |

Każdy plan na optimum lub z nową najlepszą wartością sprawdzamy w HSEval
(`scripts/verify_evaluator_hseval.py`) i zapisujemy XML z seedem i konfiguracją.

## 6. Pierwsze kroki

1. **E-OPT0:** rozbić koszt najlepszych planów na typy ograniczeń. Logi `experiments.py` mają to
   w `run_summary` (`by_type_after`), więc wystarczy porównanie PR #92
   (`data/logs_ucb_compare/`). Logi strojenia (test4) tego pola nie mają. To wskaże, które typy
   miękkie dominują na każdej instancji, a w grupie „najpierw twarde”, które typy twarde zostają.
2. **Raport luki:** dodać do raportów eksperymentów kolumny `gap_to_lb` i `at_optimum` liczone
   z `data/xhstt2014/best_known.csv`.
3. **Próba LLM na R1 przy długim budżecie** (np. BR-SA-00 i GR-PA-08, czyli instancje blisko
   optimum, 1 mln iteracji): ile wywołań, ile przyjętych heurystyk, czy poprawiają koszt miękki.
4. Na tej podstawie decyzja o D2 (diagnostyka i `kb/` dla kosztu miękkiego) i o budżecie E-OPT2.

## 7. Ryzyka

- **Brakuje czasu, a nie pomysłów:** jeśli E-OPT1 pokaże, że luka spada z budżetem bez plateau,
  wkład LLM-a trzeba mierzyć przy dużym budżecie, a to kosztowne na GPU.
- **LLM rzadko się odpala:** przy dostrojonym solverze stagnacja przychodzi późno. Wyzwalacz musi
  być częścią projektu eksperymentu, a nie stałą.
- **Optimum może wymagać ruchów, których nie mamy:** np. na KS-PR-11 luka jest bardzo duża. Wtedy
  D5 albo dedykowane ruchy.
- **Poprawność:** każda zmiana ewaluatora lub delty wymaga ponownej weryfikacji z HSEval
  (zasada z CLAUDE.md).

## 8. Poza zakresem (możliwe rozszerzenie)

Otwarte rekordy (DK-\*, NL-KP-\*, UK-SP-06, AU-BG-98, zob. `best_known.csv`, `optimal = False`)
wymagają przydziału zasobów. Odłożone; wrócimy do nich tylko po osobnej decyzji o rozszerzeniu
zakresu.
