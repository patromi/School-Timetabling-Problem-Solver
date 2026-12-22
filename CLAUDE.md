# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Projekt: LLM-Driven RL Hyper-Heuristic for the School Timetabling Problem

### Kontekst

To jest praca inżynierska. Budujemy system rozwiązujący problem układania planów lekcji (school timetabling) na benchmarku XHSTT, oparty na selekcyjnej hiper-heurystyce sterowanej przez RL, w której LLM generuje nowe heurystyki niskiego poziomu rozszerzające pulę operatorów.

Priorytety projektu (w tej kolejności): poprawność > powtarzalność eksperymentów > czytelność kodu > wydajność > liczba funkcji. Kod będzie opisywany w pracy dyplomowej i pokazywany na obronie — ma być prosty do wytłumaczenia.

### Problem

- Benchmark: XHSTT (archiwum XHSTT-2014, instancje XML ze strony projektu HSTT Uniwersytetu Twente).
- Instancja = Times (sloty czasowe pogrupowane w dni), Resources (nauczyciele, klasy, sale), Events (lekcje z czasem trwania i przypisanymi zasobami), Constraints (~16 typów, twarde = Required i miękkie).
- **Ograniczenie zakresu (celowe):** pracujemy wyłącznie na instancjach, w których podział zdarzeń jest ustalony, a zasoby preprzypisane. Jedyna decyzja to przypisanie czasu startu każdemu zdarzeniu. Rozwiązanie = tablica `event_id -> start_time`.
- Koszt rozwiązania to para (infeasibility, objective) porównywana leksykograficznie: suma kar za ograniczenia twarde, potem miękkie. Wagi i funkcje kosztu (Linear/Quadratic/Step) są zdefiniowane w XML-u instancji — implementujemy specyfikację, nie projektujemy własnej oceny.
- Dla selektora RL koszt spłaszczamy do skalaru: `HARD_MULTIPLIER * infeasibility + objective`, ale w logach i raportach zawsze trzymamy parę osobno.

### Architektura (decyzje już podjęte — nie zmieniaj ich bez pytania)

1. **Solver** — pętla lokalnego przeszukiwania. Heurystyka proponuje kandydata, solver decyduje o akceptacji (reguła symulowanego wyżarzania). Akceptacja jest oddzielona od selekcji i od heurystyk.
2. **Pula heurystyk** — każda heurystyka (ręczna i wygenerowana przez LLM) implementuje identyczny kontrakt:
   `apply(solution: Solution, instance: Instance, rng: random.Random) -> Solution`
   Heurystyka zwraca kandydata; nigdy nie modyfikuje wejścia in-place; nie podejmuje decyzji o akceptacji.
3. **Selektor RL** — kontekstowy UCB na niezależnych statystykach per heurystyka:
   - stan dyskretny: `(naruszenia_twarde: {0,1}, stagnacja: {niska, srednia, wysoka})` — 6 stanów,
   - statystyki: słownik `(stan, h_id) -> [Q, n]`,
   - wybór: `argmax Q + c*sqrt(ln N / n)`, dla `n == 0` priorytet nieskończony,
   - aktualizacja Q: średnia wykładnicza `Q <- (1-alpha)*Q + alpha*r`, alpha 0.02 (pierwotnie ~0.08; przy 0.08 rzadkie sukcesy zanikały po kilkunastu wywołaniach, wszystkie Q spadały do ~0 i UCB w późnej fazie wybierał heurystyki niemal równomiernie),
   - perturbacje (`small_perturbation`, `large_perturbation`) uruchamia solver przy stagnacji; selektor ich nie wybiera,
   - nagroda binarna: `r = 1` jeśli kandydat poprawia bieżące rozwiązanie, inaczej `0`, + bonus za pobicie najlepszego globalnego rozwiązania (pierwotnie względna poprawa `(koszt_przed - koszt_po)/koszt_przed`; zmienione, bo przy spłaszczonym koszcie poprawa miękka przy naruszeniach twardych dawała nagrodę ~1e-6 i wszystkie Q ≈ 0 — UCB działał jak round-robin),
   - optymistyczna inicjalizacja Q dla nowych heurystyk, okres ochronny min. 100 wywołań przed usuwaniem,
   - usuwanie: tylko gdy pula > limit (20), heurystyka ma n > 100 i najgorsze Q; heurystyki ręczne mają flagę `protected` i nie są usuwane.
   - ŻADNEGO deep RL (sieci neuronowe) — świadoma decyzja projektowa.
4. **Generator LLM** — wyzwalany stagnacją (brak poprawy najlepszego rozwiązania przez K iteracji). Dostaje diagnostykę (NIE cały plan): rozkład naruszeń per typ ograniczenia, ranking skuteczności heurystyk w puli, opis stagnacji, sygnatury istniejących heurystyk. Generuje kod Pythona nowej heurystyki zgodnej z kontraktem. Kilku kandydatów na wywołanie (np. 5).
5. **Sandbox i walidacja 4-stopniowa** kodu od LLM-a:
   - (1) parsowanie + analiza statyczna (whitelist importów, zakaz io/os/sys/eval/exec),
   - (2) wykonanie w osobnym procesie z twardym timeoutem,
   - (3) walidacja semantyczna wyniku (struktura rozwiązania poprawna, żadne zdarzenie nie zgubione/zduplikowane),
   - (4) test skuteczności: N uruchomień na instancjach testowych, statystyczna poprawa względem stanu wejściowego.
   Heurystyka wchodzi do puli tylko po przejściu wszystkich bramek i tylko w punkcie synchronizacji (stagnacja/restart), nigdy w środku epizodu. Logujemy acceptance rate.
6. **Ewaluacja przyrostowa (delta)** dla ruchów z puli podstawowej; po heurystykach od LLM-a pełna ewaluacja. Inwariant testowany w pytest: po dowolnej sekwencji ruchów koszt liczony przyrostowo == koszt liczony od zera.
7. **Weryfikacja zewnętrzna:** eksport rozwiązań do XML XHSTT i sprawdzanie ewaluatorem HSEval. Zgodność kosztów z HSEval to warunek zaliczenia etapu ewaluatora.

### Etapy (realizuj po kolei; nie zaczynaj następnego przed spełnieniem definition of done)

#### Etap 1 — Parser i model danych
Parser XML (lxml/ElementTree) dla wybranych instancji XHSTT. Klasy `Instance`, `Solution`. Po parsowaniu wszystko przeliczone na indeksy int (czasy 0..T-1, zasoby 0..R-1) + struktury pomocnicze (zdarzenia per zasób, mapowania grup).
**DoD:** wczytuje min. 3 instancje z archiwum bez błędów; testy jednostkowe na liczbach zdarzeń/zasobów/czasów zgodnych z opisem instancji.

#### Etap 2 — Pełny ewaluator + eksport + HSEval
Implementacja funkcji kosztu dla typów ograniczeń występujących w wybranych instancjach (nie wszystkich 16 — tylko potrzebnych). Eksport rozwiązania do XML.
**DoD:** dla kilku rozwiązań (w tym losowych i najlepszych znanych z archiwum) koszt naszego ewaluatora == koszt HSEval.

#### Etap 3 — Delta evaluation
Przyrostowe przeliczanie kosztu przy przesunięciu jednego zdarzenia.
**DoD:** test pytest: 10 000 losowych ruchów, po każdym asercja delta == pełna ewaluacja; benchmark pokazujący przyspieszenie.

#### Etap 4 — Pula heurystyk ręcznych
6–10 operatorów zgodnych z kontraktem: move (jedno zdarzenie na losowy/najlepszy slot), swap (zamiana czasów dwóch zdarzeń), Kempe chain, ruin-and-recreate (mała porcja), operator naprawczy naruszeń twardych, perturbacja duża.
**DoD:** każda heurystyka ma test: zwraca strukturalnie poprawne rozwiązanie, nie modyfikuje wejścia.

#### Etap 5 — Pętla solvera
Symulowane wyżarzanie jako mechanizm akceptacji + losowa selekcja heurystyk (baseline). Śledzenie najlepszego rozwiązania, sygnał stagnacji, logowanie (koszt w czasie, użycia heurystyk).
**DoD:** na małej instancji solver redukuje naruszenia twarde do 0 i poprawia miękkie; przebieg powtarzalny przy ustalonym seedzie.

#### Etap 6 — Selektor UCB
Implementacja selektora wg specyfikacji powyżej (klasa `Selector`: `add_heuristic`, `select`, `update`), definicja stanu, progi stagnacji.
**DoD:** eksperyment porównawczy losowa selekcja vs epsilon-greedy vs UCB na min. 3 instancjach, 10+ seedów, wykres udziału wywołań per heurystyka w czasie.

#### Etap 7 — Integracja LLM
Budowa promptu diagnostycznego, klient API (z cache odpowiedzi na dysku!), sandbox (osobny proces + timeout + whitelist importów), pipeline walidacji 4-stopniowej, wejście heurystyk do puli z optymistyczną inicjalizacją.
**DoD:** pełny przebieg end-to-end: stagnacja -> generacja -> walidacja -> min. 1 heurystyka zaakceptowana i używana przez selektor; logi acceptance rate i pochodzenia heurystyk.

#### Etap 8 — Framework eksperymentów
Skrypt uruchamiający macierz konfiguracji: {losowy, epsilon-greedy, UCB} x {pula statyczna, LLM-offline, LLM-online} x instancje x seedy. Równe budżety (limit ewaluacji lub czasu; czas LLM raportowany osobno). Wyniki do CSV, wykresy (matplotlib), test Wilcoxona dla porównań par konfiguracji.
**DoD:** jedna komenda odtwarza wszystkie wyniki i wykresy do rozdziału eksperymentalnego.

### Zasady techniczne

- Python 3.11+, standardowa struktura pakietu (`src/` lub płaski pakiet), `pytest`, type hints wszędzie, docstringi po polsku lub angielsku — konsekwentnie.
- Zależności minimalne: lxml, numpy, matplotlib, pytest; klient API LLM. Bez ciężkich frameworków RL.
- Wszędzie jawny `random.Random(seed)` przekazywany przez parametry — nigdy globalny random. Każdy eksperyment w pełni odtwarzalny z seeda i pliku konfiguracyjnego.
- Logowanie do plików (JSON lines): każdy ruch NIE musi być logowany, ale każda zmiana najlepszego rozwiązania, każda decyzja selektora w agregatach okienkowych, każde wywołanie LLM (prompt, odpowiedź, wynik walidacji) — tak.
- Kod generowany przez LLM zapisujemy na dysk (katalog `generated/`) z metadanymi (kiedy, z jakiej diagnostyki, wynik walidacji) — to materiał do rozdziału pracy.
- Commity per etap, README z instrukcją odtworzenia eksperymentów.

### Jak pracować

Pracuj etapami. Przed rozpoczęciem etapu przedstaw krótki plan plików i interfejsów do akceptacji. Po zakończeniu etapu uruchom testy i pokaż wyniki DoD. Jeśli coś w specyfikacji jest niejednoznaczne albo widzisz lepsze rozwiązanie sprzeczne z decyzjami powyżej — zapytaj, zanim zmienisz.

## Bieżący stan implementacji (repo)

> **Decyzja (18.10.2026): kryterium akceptacji to zawsze symulowane wyżarzanie (SA).** LAHC jest
> rozwiązaniem historycznym z etapu przejściowego — zostaje w kodzie wyłącznie jako opcja
> (`--acceptance lahc`) do porównań i odtworzenia starszych wyników. Nowe eksperymenty, wyniki do pracy
> i domyślne ustawienia mają używać SA (`--acceptance sa`; w `experiments.py` — `AutoSAAcceptance`
> z temperaturą dobieraną do budżetu czasu, w `run_solver.py` — `SimulatedAnnealingAcceptance`).
> Plik pętli nadal nazywa się `src/lahc.py` (`run_lahc`), ale samo kryterium akceptacji jest
> wymienne (`src/acceptance.py`). Opis poniżej dotyczy stanu sprzed tej decyzji.
>
> **Domyślna konfiguracja (18.10.2026, issue #82, „konfiguracja 5”):** UCB (`c = 0.02`, `alpha = 0.02`,
> nagroda binarna, perturbacje poza pulą selektora), SA z temperaturą startową 1e-2 kosztu startowego
> (`AutoSAAcceptance`), heurystyka `repair_clash` w puli, start zachłanny `build_greedy`. W eksperymencie
> na 10 seedach dała 25/30 planów wykonalnych na BR-SA-00, GR-H1-97 i GR-PA-08 (bazowo 13/30) —
> **wynik nieaktualny:** liczony ewaluatorem sprzed PR #90, niezgodnym z HSEval na GR-H1-97 i GR-PA-08
> (zob. „Zgodność ewaluatora z HSEval” niżej); wiarygodna jest tylko część dla BR-SA-00.
> Wyniki i wykresy: `data/results/report_final/`. Konfigurację sprzed tej pracy przywraca jedna flaga
> `experiments.py --preset bazowy` (SA 1e-3, start losowy, perturbacje w puli selektora, UCB alpha 0.08,
> bez `repair_clash`); każdy z tych elementów ma też osobną flagę. Skrót `sa` w kolumnie `acceptance`
> oznaczał przed 18.10.2026 T0 = 1e-3 — nowe pliki mają jednoznaczną kolumnę `acceptance_detail`.
>
> **Konfiguracja ze strojenia (24.11.2026, `scripts/tune_selector.py`, rundy 1–2):** w `experiments.py`
> domyślnie SA chłodzone przez pozostały budżet (`--reheat remaining`), T0 = 0.01 dla random i
> epsilon-greedy, 0.02 dla UCB (`TUNED_SA_T0`), **bez perturbacji** (`--perturbations` je włącza),
> `idle_limit` = 6000 (wyznacza już tylko progi stanów UCB i wyzwalacz LLM). UCB bez zmian: c = 0.02,
> alpha = 0.02, bonus 0.1, 6 stanów. Poprzednie ustawienia przywraca `--preset przed_strojeniem`.
> Wnioski: `docs/wnioski_strojenie_2026-11-24.md`. Strojenie objęło GR-PA-08, GR-H1-97 i ZA-LW-09, liczone
> wtedy niezgodnie z HSEval — wybór parametrów warto potwierdzić po powtórzeniu przebiegów.
>
> **Nagroda leksykograficzna (24.11.2026, opcja, nie domyślna):** cel to najpierw koszt twardy, potem
> miękki, a nagroda binarna nie odróżnia poprawy twardej od miękkiej (UCB głodził `repair_clash`).
> `run_lahc(reward_mode="lex")` / selektor `ucb-lex` w `experiments.py`: w stanie niewykonalnym 1 za
> mniej naruszeń twardych, 0.1 za samą poprawę miękką, w wykonalnym jak binarna. Test w trzeciej
> rundzie `tune_selector.py` (`TUNE_V3=1`); domyślną zmieniamy dopiero po wynikach.
>
> **Zgodność ewaluatora z HSEval (29.11.2026, PR #90) — DoD etapu 2 spełnione.** Porównanie kosztu
> *per ograniczenie* z raportem HSEval 2.14 (`scripts/verify_evaluator_hseval.py`): 125/125 rozwiązań
> zgodnych na wszystkich 25 instancjach (losowe ×2, zachłanne, po solverze, niepełne); wynik w
> `data/results/hseval_parity/`. Naprawione wtedy: parser pomijał `<Event><ResourceGroups>` (klasy znikały
> z lekcji w GR-* i NL-KP-03/05); `AvoidUnavailableTimes` pomijało `<TimeGroups>` (KS-PR-11, GR-*); punkty
> zastosowania liczone jako zbiór zamiast z krotnością; `LimitWorkload` liczony inaczej niż w KHE;
> konstruktor nie dzielił zdarzeń dłuższych niż dzień (ZA-LW-09 dawał plany odrzucane przez HSEval);
> walidator ucinał objective do 99999. **Wyniki sprzed 29.11.2026 na GR-H1-97, GR-PA-08, GR-P3-10,
> KS-PR-11 i ZA-LW-09 są niezgodne z HSEval i do powtórzenia** (m.in. `static_v2/*`, EXP-L1, `tuning*/`,
> `final_c*`, `feasibility_*`); na pozostałych instancjach koszty się nie zmieniły (na ZA-WD-09 zmienił
> się tylko podział jednego zdarzenia w konstruktorze). Po każdej zmianie ewaluatora uruchom skrypt
> weryfikacji — test jednostkowy nie zastąpi porównania z HSEval na prawdziwych instancjach.

> **Uszczelnienie pipeline'u LLM (06.12.2026, issue #97).** Kod od LLM-a działa w jednej przestrzeni
> nazw (`sandbox.exec_namespace`) w kroku 2, kroku 4 i w pętli. Krok 2/3 to 5 wywołań w podprocesie
> z pełną kontrolą struktury (`sandbox.structure_error`: te same `event_ref`/`duration`/zasoby, legalne
> starty, nietknięte wejście i instancja). Krok 4 odrzuca heurystyki, które nic nie zmieniają. Każda
> heurystyka LLM w puli jest owinięta w `src/llm/guard.py` (kopia wejścia, dowolny wyjątek albo zły wynik
> → nieudany ruch, limit czasu przez SIGALRM, usunięcie po 3 błędach; liczniki `llm_runtime_errors`,
> `llm_dropped`). Kod LLM może zmieniać **tylko czasy**. Funkcje `event_resource_ids`/`time_slots`
> (`src/llm/helpers.py`) dają pełne zasoby zdarzenia; bez nich DeepSeek-R1 szukał kolizji w samym
> `SolutionEvent.resources` (puste przy zasobach przypisanych z góry) i nic nie przesuwał.
> Najlepsze parametry ze strojenia (runda 4, F-race, `data/results/tuning_v4/best_config.json`) są
> zapisane w `configs/tuned.json` i od 07.12.2026 są **domyślne w `experiments.py`**: UCB c 0.00148,
> alpha 0.00157, premia 0.791, nagroda `lex`, idle 8596, SA T0 0.00933 → t_end 0.0101;
> epsilon-greedy eps 0.5, alpha 0.024; random tylko SA. Domyślna konfiguracja wyłącza się sama (z
> komunikatem) przy `--preset`, akceptacji innej niż `sa`, selektorze spoza pliku (ablacje typu
> `ucb-c=0.1`) albo ręcznym `--idle-limit`/`--reheat`/`--untuned-sa`/`--perturbations`;
> `--tuned none` wyłącza ją wprost, `--tuned <plik>` podaje inny wynik strojenia.
> **PR #92 (MartinDuck, scalony 07.12.2026) bez zmiany domyślnych:** `--selectors ucb-discounted`
> (`DiscountedUCBSelector`, gamma 0.997, nagroda lex + tłumienie kosztu pracy; `ucb-discounted-g=<gamma>`)
> i `--acceptance sa-lex` (`LexicographicSAAcceptance`, dwutrybowe SA na parze (twarde, miękkie) z
> kalibracją z próbkowania) to opcje; `ucb` i `sa` znaczą to samo co wcześniej (też w `run_solver.py`).
> Naprawa `kempe_chain_move` (dwudzielny łańcuch, zdarzenia wielogodzinne) i szybszy `ruin_and_recreate`
> działają zawsze, więc **wyniki sprzed scalenia (strojenie, test4) liczono na starym Kempem**.
> Porównanie: `scripts/slurm_compare_ucb_variants.sh` (dostrojone vs `ucb-discounted` z `sa-lex`/`sa`).
> **Cel: optimum na 13 instancjach (07.12.2026, `docs/cel_optimum.md`).** Rekordy i dolne ograniczenia:
> `data/xhstt2014/best_known.csv` (na wszystkich 13 rekord = LB); wyniki `experiments.py` mają kolumny
> `gap_to_lb` i `at_optimum`. LLM nakierowany na koszt miękki: wariant `b` po osiągnięciu planu
> wykonalnego pokazuje najdroższe punkty naruszeń miękkich (zasób/zdarzenie/grupa z rozkładem zajętości;
> `src/llm/violations.py`, koszt per punkt z krotnością = koszt ograniczenia), `rag` wybiera plik `kb/`
> po dominującym typie miękkim. Wyzwalacze: `--llm-on-feasible` (raz przy pierwszym planie wykonalnym),
> `--llm-feasible-period N` (co N iteracji w fazie wykonalnej). Heurystyka LLM bez poprawiającego
> kandydata w `LLM_PRUNE_CALLS` = 300 wywołaniach jest usuwana (`--llm-prune-calls 0` wyłącza; decyzja
> autora 07.12.2026, bo dostrojone UCB rozkłada wywołania prawie równo i bezużyteczna heurystyka
> zabierała ~1/|pula| budżetu); licznik `llm_unproductive_dropped`.
> Na BR-SA-00 każda z 6 klas ma lekcje we wszystkich 25 slotach, więc pojedyncze przesunięcie zawsze
> tworzy kolizję; 28/28 przyjętych heurystyk R1 psuło plan wykonalny. Stąd: sekcja „Instance structure”
> w prompcie (`helpers.full_resources`), funkcje `move_is_clash_free`/`swap_is_clash_free`/`swap_times`/
> `resource_busy_slots` w sandboksie, wzorzec zamiany w `kb/`, a krok 4 przy wykonalnym wejściu odrzuca
> heurystykę bez ani jednego wykonalnego wyniku w 30 wywołaniach.
> pliki LLM (kod, replay, cache) idą do `--llm-dir` (domyślnie `<output>_llm/`), żeby nowy eksperyment
> nie odtwarzał heurystyk ze starego. Audyt dowolnego korpusu: `scripts/audit_llm_corpus.py`.
> Nowa heurystyka w UCB (`add_heuristic`) startuje z Q równym najlepszemu Q wypróbowanych heurystyk
> w danym stanie (stałe 0.5 przy dostrojonym alpha = 0.00157 dało dwóm bezużytecznym heurystykom R1
> 54% pozostałego budżetu); wymuszona eksploracja (n = 0) nadal wybiera ją najpierw.
>
> **Warianty promptu i tryb ruchów (07.12.2026, issue #97).** `--llm-variants a/b/rag` to trzy wersje
> promptu w trybie „LLM pisze heurystykę” (a: agregaty, b: + przykłady kolizji, rag: + plik z `kb/`
> wybrany regułowo po typie ograniczenia twardego o największym łącznym koszcie). Kod LLM dostaje też
> `constraint_event_refs`/`constraint_resource_ids` (grupy zdarzeń to głównie Courses, których nie ma
> w `Event.group_refs`); `event_ref` nie jest unikalny (zdarzenia dzielone na kawałki). Fragmenty kodu
> z `kb/` są uruchamiane w sandboksie w `tests/test_llm_variants.py`. `--llm-operator 1/2/3/all` to
> osobny tryb „LLM robi ruchy” (`src/llm/operator.py`): działa też bez generatora, każdy błąd to
> nieudane wywołanie, czas LLM nie liczy się do budżetu, kawałki zdarzeń mają własne id (`e<indeks>`);
> liczniki `llm_op_calls/improved/failures`. Na R1 (06–07.12.2026) heurystyki przechodziły 17/30
> (a 4, b 6, rag 7 na 10), a operatory ruchów nie poprawiły planu ani razu (naprawiają tylko naruszenia
> twarde, a dostrojony solver często dochodzi do planu wykonalnego przed pierwszą stagnacją).
>
> **LNS i wybór fragmentu przez LLM (08.12.2026, decyzja autora; `docs/plan_lns_2026-12-09.md`).**
> `src/lns.py`: operator `lns_repair` (`LNS_HEURISTIC`) burzy fragment i odbudowuje go dokładnie,
> przeszukiwaniem z nawrotami z odcinaniem gałęzi. Dolne ograniczenie obejmuje ClusterBusyTimes
> i LimitIdleTimes, a koszt reszty ograniczeń jest zapasem w warunku odcięcia, więc odcinanie jest
> poprawne na każdej instancji. Budżet węzłów, nie czasu, więc wynik zależy tylko od seeda. Działa
> tylko na planie wykonalnym (inaczej ValueError). Domyślny fragment to 4 zasoby (z wagą ich kosztu)
> × 2 dni. Nie jest w `MANUAL_HEURISTICS`; `experiments.py --lns none random` to wymiar macierzy
> (kolumna `lns`). `--llm-variants frag` (`src/llm/fragment.py`): LLM pisze tylko
> `choose_fragment(solution, instance, rng) -> list[int]`, a odbudowa jest stała. Ma własną 4-krokową
> walidację, a strażnik (`GuardedApply(check=fragment_error)`) siedzi w `Heuristic.guard`. LLM
> wywoływany jest tylko przy planie wykonalnym, więc potrzebuje `--llm-on-feasible` /
> `--llm-feasible-period`. Na lokalnych optimach BR-SA-00 (koszt 52–76 po 300 tys. it.) LNS w 5 min
> zszedł średnio do 44, a przy równym czasie solver + LNS dał średnio 38 wobec 62 samego solvera
> (5 seedów).
>
> **Pamięć wyników wyboru fragmentu (15.12.2026, `--llm-memory`, domyślnie wyłączona; punkt (b)
> planu LNS).** Dotyczy wariantów `frag`/`seed`. `run_lahc(llm_memory=True)` liczy dla każdego
> choosera od LLM wywołania (także nieudane), poprawy i sumę spadku kosztu. Od drugiego wywołania
> LLM prompt pokazuje kod i wyniki najlepszego i najgorszego (≥ 100 wywołań, po średnim spadku na
> wywołanie) oraz ostatniego choosera z tego przebiegu (`fragment.select_memory`), z prośbą
> o poprawioną wersję. Kod choosera niesie `Heuristic.code`. Replay z pamięcią ma osobny klucz
> (`seed+mem`); pierwsze wywołanie ma prompt jak bez pamięci, więc trafia w ten sam cache. Kolumna
> CSV `llm_memory` jest w kluczu `--resume`. Pełny eksperyment: `scripts/slurm_lns_llm_full.sh`
> (bez LNS / random / adaptive na 13 instancjach, `seed` / `seed+mem` / `frag` na 4; budżet
> w iteracjach), analiza `scripts/analyze_lns_llm.py`, schemat `docs/img/lns_llm.png`
> (`scripts/diagram_lns_llm.py`). Wynik (15.12.2026, `data/results/lns_llm_full_2026-12-15/ANALIZA.md`):
> LNS random pomaga tam, gdzie jest plan wykonalny; adaptive ≤ random; `seed` vs random 19/2/19
> (wygrane z większego udziału LNS w budżecie, bo każdy chooser to osobne ramię UCB); pamięć szkodzi.
>
> **LNS wokół naruszeń (15.12.2026, issue #107, `--lns violation`, opcja).** Po 100 tys. it. koszt
> po LNS random to w dużej części typy, których domyślny fragment nie widzi (PreferTimes,
> LimitBusyTimes, AvoidUnavailableTimes, SpreadEvents, LinkEvents), a lekcja nie mogła zmienić dnia.
> `violation_fragment` losuje punkt naruszenia miękkiego z wagą jego kosztu (z
> `IncrementalEvaluator.point_costs()`, bez dodatkowej ewaluacji), bierze jego lekcje z ≤ 2 dni,
> otwiera 1 dzień docelowy (najmniej zajęty dla zasobów fragmentu), dokłada wyrównanych partnerów
> LinkEvents i lekcje o wspólnych zasobach (≤ 16). `rebuild(days=...)` pozwala umieszczać lekcje
> w dniach docelowych; dolne ograniczenie bez zmian (zostaje poprawne, test z `prune=False`).
>
> **Poprawki po teście LLM + `ucb-discounted` + `sa-lex` (15.12.2026, issue #97).** Test na BR-SA-00
> (`data/results/llm_disc_salex_50k_2026-12-15/ANALIZA.md`, warm start: `..._warm_2026-12-15/`).
> (1) `DiscountedUCBSelector.add_heuristic` zasiewa statystyki dyskontowane Q wybranym przez
> `UCBSelector.add_heuristic` (najlepsze wypróbowane w stanie), nie stałym 0.5 o wadze 5 — wcześniej
> raport pokazywał 0.1, a wybór widział 0.5. (2) Prompt ma sekcję „Constraint parameters”: jeden
> przykład `params` na typ ograniczenia z instancji (R1 zgadywał `MaxDays` zamiast `Maximum`), więc
> **klucze cache/replay promptów a/b/rag są inne niż wcześniej**. (3) Przy niewykonalnym najlepszym
> planie licznik stagnacji LLM zeruje tylko spadek kosztu twardego (`_resets_llm_stagnation`);
> stany UCB bez zmian. (4) LLM nie jest wołany, gdy zostało < `LLM_MIN_REMAINING` = 10% budżetu
> (`run_lahc(llm_min_remaining=...)`). (5) Usuwanie heurystyki LLM w oknach po `LLM_PRUNE_CALLS`
> wywołań: okno bez poprawy → usunięcie, okno z poprawą → nowe okno (wcześniej jedna poprawa
> chroniła ją do końca). Nie zmienione (do decyzji): krok 4 walidacji przy wykonalnym wejściu
> (bramka „nie szkodzi”, zob. docstring `validator.py`), interakcja `sa-lex` z nagrodą „poprawa
> względem bieżącego” (plan błądzi przy T_hard ≈ 1), brak ewaluatora w sandboksie, brak limitu
> czasu strażnika na Windows.

> **Numba (21.12.2026, issue #108): domyślny tryb ewaluacji to `numba`** (`run_lahc`, `run_solver.py`,
> `experiments.py --evaluation numba/incremental/full`). `src/numba_eval.py` to ten sam silnik
> przyrostowy co `src/incremental.py` w kodzie maszynowym, a `src/lns_numba.py` to odbudowa LNS;
> wersje w Pythonie są wzorcem i muszą dawać ten sam wynik, te same losowania i statystyki
> (`tests/test_numba_eval.py`, `tests/test_lns_numba.py`). Zmianę reguły kosztu wprowadzaj w
> `evaluator_ref/`, `incremental.py` **i** `numba_eval.py`, potem sprawdź HSEval
> (`verify_evaluator_hseval.py`, plany z `--save-xml`: `verify_saved_xml.py`). LNS random jest 12–14×
> szybszy, a przebiegi odtwarzają job 1208098. Pierwsze uruchomienie kompiluje kod (cache na dysku).

> **Przydział sal (21.12.2026, issue #107, `src/rooms.py`) — rozszerzenie zakresu za zgodą autora.**
> Dotyczy instancji z wolnymi slotami zasobów bez `AvoidSplitAssignments` (m.in. NL-KP-03/05/09).
> `build_greedy` na końcu dopasowuje sale do wybranych czasów (`match_resources`, ścieżki powiększające,
> z uwzględnieniem twardych `PreferResources` i `AvoidUnavailableTimes`), a heurystyka `repair_resource`
> naprawia jedną lekcję ze złą, zajętą lub niedostępną salą. Żadna z 13 instancji z zakresu nie ma
> wolnych slotów, więc ich pula, start i wyniki są bez zmian. `split_resize` zachowuje salę lekcji
> (wcześniej ją gubił, a żaden ruch jej nie przywracał).

> **LNS z MIP (22.12.2026, issue #107, opcja, `uv sync --extra mip`).** `src/lns_mip.py`: fragment
> 50-300 lekcji z całego tygodnia układa HiGHS (reszta planu stała); zysk modelu = zysk ewaluatora
> (test), nieobsługiwany typ ograniczenia → `NotImplementedError` (działa m.in. na NL-KP-03/05/09,
> UK-SP-06, FI-*, GR-H1-97). Plan niewykonalny: lekcje łamiące twarde są wyjmowane i układane od nowa.
> `scripts/mip_lns.py` łączy to z solverem i LNS, `scripts/slurm_mip_lns.sh` to 192 przebiegi na
> NL-KP-03 (144 z MIP, 48 bez: `--no-mip`; plan startowy po 300 tys. albo 5 mln it.; cel: rekord 101). Lokalnie 5735 → 3025 w 20 min, potem prawie stoi. To matheurystyka poza
> pierwotną architekturą (bez selektora RL i LLM), w pracy opisać jako osobne rozszerzenie.

Obecnie zaimplementowany pipeline to construct + Late Acceptance Hill Climbing (LAHC), czyli **etap
przejściowy sprzed powyższej specyfikacji** — nie ma jeszcze selektora RL (Etap 6) ani generatora LLM
(Etap 7); akceptacja kandydatów działa wg reguły LAHC (Burke & Bykov), nie symulowanego wyżarzania z
Etapu 5 powyżej. Kontrakt heurystyk `apply(solution, instance, rng)` z Etapu 4 **jest już
zaimplementowany** (`src/heuristics.py`, `MANUAL_HEURISTICS`, 8 operatorów) i podłączony do pętli LAHC.
Delta evaluation (Etap 3) zastała w pełni zaimplementowana w module `src/incremental.py` (jako 
stanowy silnik transakcyjny `IncrementalEvaluator`) i **jest podłączona jako domyślny tryb pracy**
solvera w pętli `lahc.py`.
Struktura kodu (w tym rozbicie `evaluator_ref` i `html_report` na odpowiednie pakiety) 
odzwierciedla wykonany w całości plan refaktoryzacji z 6 września.
Sekcje poniżej opisują *ten* istniejący kod, żeby móc się w nim poruszać — traktuj powyższą specyfikację
etapów jako docelową mapę drogową do realizacji, nie jako opis obecnego stanu.

## Commands

Dependency/environment management is via `uv`; Python 3.12 is pinned (`.python-version`).

```bash
uv sync                                    # install/sync dependencies
uv run python run_solver.py --list         # list instances in the default XHSTT archive
uv run python run_solver.py AU-BG-98       # solve one instance (writes output/<id>_solution.xml + _timetable.html)
uv run python run_solver.py BR-SA-00 --iterations 50000 --seed 1 --history 30
uv run snakemake --cores all               # auto-detects data/raw/*.xml, runs the solver on each, writes data/results/summary.{csv,md}

uv run python -m pytest                              # full test suite, with coverage
uv run python -m pytest -m "not slow"          # skip long-running DoD tests (~9 min 10k-move invariant test)
uv run python -m pytest tests/test_evaluator_ref.py  # single test file
uv run python -m pytest tests/test_evaluator_ref.py::test_name -v   # single test

uv run mypy src/                           # type check (strict mode)
uv run ruff check src/                     # lint
uv run ruff format src/                    # format
uv run pre-commit run --all-files          # run all pre-commit hooks manually

docker build -t khe-validator tools/khe    # build HSEval (needs Docker Desktop running; WSL has no gcc)
uv run python scripts/verify_evaluator_hseval.py           # evaluator vs HSEval, per constraint, all instances (~9 min)
uv run python scripts/verify_evaluator_hseval.py GR-PA-08 -s 5   # selected instances, 5 s solver run
```

HSEval facts worth knowing: `hseval -c op:report constraints: <file>` gives the per-constraint/per-point XML
report (what `src/validator.py` uses; strip the CGI headers before parsing). `hseval -r` is broken in 2.14
("writable placeholder soln"), and the `-tc` table caps the objective at 99999. HSEval rejects archives with
incomplete `<MetaData>` or constraints out of schema order. Where HSEval and the written spec disagree
(e.g. `LimitWorkload` rounding), we follow HSEval and cite the KHE source in a comment — its sources are in
the `builder` stage of `tools/khe/Dockerfile` (`docker build --target builder -t khe-builder tools/khe`).

Pre-commit hooks (`.pre-commit-config.yaml`) run ruff (fix + format), mypy, and a branch-name check
(`scripts/check_branch_name.py`) on every commit. **Branches must be named `issue#<number>[-description]`**
(e.g. `issue#45-add-solver`); `main`/`master`/`develop`/`release` are exempt.

Note: use `uv run python -m pytest`, not bare `uv run pytest` — `pyproject.toml` has no `[build-system]`
table, so `uv run pytest`'s console-script entry point never gets the repo root on `sys.path`, and importing
`src` (the package directory at the repo root) fails with `ModuleNotFoundError`. `python -m
pytest` adds the current directory to `sys.path`, which fixes it. Same reasoning applies to `mypy`: plain
`uv run mypy src/<file>.py` follows imports into the rest of `src` and surfaces ~37 pre-existing
`mypy --strict` errors unrelated to whatever you're checking — pass `--follow-imports=silent` to scope the
report to just the file you're checking.

## Architecture

**`src/` is the actual solver engine** — a flat package directory at the repo root (not a `src/<pkg>/`
layout; `import src.model` etc.). The real CLI entry point is `run_solver.py` at the repo root.

Pipeline (see `run_solver.py`):

```
parser.parse_archive(xml)  -> list[Instance]
construct.build_initial(instance, rng)  -> Solution           (naive, constraint-blind, structurally valid)
lahc.run_lahc(instance, initial, rng, moves=...)  -> (best Solution, cost)
    - each step: pick a move from moves.py, apply it, score with evaluator_ref.total_cost
xml_writer.render_archive_with_solution_groups(...)  -> XHSTT XML  (for submission/HSEval validation)
html_report.render_timetable_page(...)  -> human-readable HTML timetable + per-constraint cost breakdown
```

Module responsibilities inside `src/`:
- `model.py` — plain dataclasses for the XHSTT object model (`Instance`, `Event`, `Constraint`, `Solution`, ...).
  `Constraint` keeps type-specific parameters in a generic `params: dict` rather than per-type fields, since
  XHSTT defines 16 constraint types and explicitly allows extension.
- `parser.py` — parses XHSTT archive XML (`<HighSchoolTimetableArchive>`) into `Instance`/`SolutionGroup` objects.
  An Event's `<ResourceGroups>` are expanded into preassigned, role-less `EventResource`s (GR-*, NL-KP-03/05
  attach classes to lessons only this way).
- `construct.py` — greedy initial-solution builder; fills every unassigned time/resource slot arbitrarily but
  structurally validly (respects `SplitEventsConstraint` bounds, resource types, non-overflowing time spans).
  An event longer than any day is split into pieces that have a valid start (ZA-LW-09, ZA-WD-09).
  In an instance with no `SplitEventsConstraint` at all, an event covered by a `SpreadEventsConstraint`
  goes into one-period pieces (08.12.2026; of the 25 instances this changes only ZA-WD-09). In whole
  pieces no ZA-WD-09 class fits its 6×7 week, so every run kept ≥ 42 clashes; results on ZA-WD-09 from
  before this change are bounded by that and not comparable.
  `linked_event_groups` lists the LinkEvents groups (members in instance order: the group lookup is a
  set, and its order would make runs irreproducible). Both constructors start the k-th piece of every
  event in a group on the same time (`build_greedy` places such pieces as one unit), and the
  `linked_move` heuristic moves them together (08.12.2026). On ZA-WD-09 LinkEvents was 91% of the soft
  cost; GR-H1-97/GR-P3-10/GR-PA-08 have it as a Required constraint, so results there change too.
  A `Heuristic` with `applicable` set is left out of the pool by `run_lahc` on instances where it is
  false, so instances without LinkEvents keep exactly their pool, construction and results.
  Also link-aware since then: `move_best` moves a piece together with its partners lined up on the same
  time (`_aligned_partners`), and `kempe_chain` couples soft LinkEvents too (before: Required only).
  `split_resize` is left out where no event can be split in more than one way (`_has_resizable_event`;
  in scope: GR-H1-97, GR-P3-10, GR-PA-08, ZA-WD-09), where it only raised or scattered pieces.
- `moves.py` — local-search moves (`time_reassign_move`, `time_swap_move`, `resource_reassign_move`) used by
  LAHC. Each returns a *new* `Solution` built via `dataclasses.replace` + structural sharing rather than a deep
  copy — deep-copying the whole solution was profiled as a major hot spot on large instances.
- `lahc.py` — Late Acceptance Hill Climbing search loop (Burke & Bykov).
- `evaluator_ref/` — the reference cost evaluator (package): one `_evaluate_*_constraint` function per XHSTT
  constraint type (`constraints.py`), dispatched by `evaluate_constraint`; `total_cost` combines them
  lexicographically (`infeasibility * 1_000_000 + objective`, so any Required-constraint violation dominates all
  objective cost). Matches HSEval point for point (see the HSEval note above). Points of application count
  **with multiplicity** (`_resource_point_counts` / `_event_point_counts`): a resource or event selected twice by
  AppliesTo is charged twice, as in HSEval; `_resources_in_applies_to` / `_events_in_applies_to` are the
  de-duplicated sets, for membership tests only. Any rule change here must be mirrored in `incremental.py` /
  `evaluation_index.py` (the delta engine reimplements each deviation). Heavily uses `functools.lru_cache`
  keyed off `id(instance)` (via an in-process `_INSTANCE_REGISTRY`) to avoid recomputing static per-instance
  data (event group membership, valid start times, etc.) on every evaluation — these functions get called
  hundreds of thousands of times per LAHC run.
- `validator.py` — runs HSEval (local binary, WSL or the `khe-validator` Docker image) on an exported solution;
  `HSEvalResult` carries exact infeasibility/objective and `constraint_costs` per constraint.
- `xml_writer.py` — renders `Solution`/`SolutionGroup` back into XHSTT-compliant XML, and can slice a single
  `<Instance>` out of a multi-instance archive for standalone submission.
- `html_report.py` — renders a human-readable timetable grid + constraint scoring page from a solved instance.

Other top-level paths:
- `data/xhstt2014/XHSTT-2014.xml` — the real 25-instance XHSTT archive used as `run_solver.py`'s default input.
- `data/raw/` — individual instance XML files auto-detected by the `Snakefile` (`glob_wildcards`); `data/processed/`
  and `data/results/` are its output directories (`data/results/summary.csv`/`summary.md` are committed as a
  checked-in example of that output).
- `archive/itc2019_parser/` — legacy parser for the older ITC-2019 format; superseded by `src/parser.py`
  and kept only for reference.

## Conventions

- User-facing CLI output (`run_solver.py`) and some docstrings/comments are in Polish; keep new user-facing
  CLI text in Polish for consistency. Code identifiers stay in English.
- `mypy` runs in `strict` mode; `ruff` has `ANN` (annotation coverage) enabled — new code needs full type hints.
