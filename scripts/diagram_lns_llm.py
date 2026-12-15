"""Schemat LNS + LLM (wybór fragmentu przez LLM, issue #106) do docs/img/lns_llm.png.

uv run python scripts/diagram_lns_llm.py
"""

from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyArrowPatch, FancyBboxPatch

OUT = Path(__file__).parent.parent / "docs" / "img" / "lns_llm.png"
W, H = 2250, 1450
INK = "#1f2937"
LINE = "#334155"
RED = "#b91c1c"
FILL = {
    "solver": "#dbe8fb",
    "data": "#fdf1c7",
    "llm": "#ece8fd",
    "check": "#dcfae6",
    "plain": "#ffffff",
}
PANEL = {"a": "#f1f4f9", "b": "#faf5fd", "c": "#effbf3"}

fig = plt.figure(figsize=(W / 100, H / 100), dpi=100)
ax = fig.add_axes((0, 0, 1, 1))
ax.set_xlim(0, W)
ax.set_ylim(H, 0)
ax.axis("off")


def panel(x: float, w: float, title: str, sub: str, color: str) -> None:
    ax.add_patch(
        FancyBboxPatch(
            (x, 110),
            w,
            1280,
            boxstyle="round,pad=0,rounding_size=14",
            fc=color,
            ec="#cbd5e1",
            lw=1.5,
        )
    )
    ax.text(
        x + w / 2,
        155,
        title,
        ha="center",
        va="center",
        fontsize=17,
        fontweight="bold",
        color=INK,
    )
    ax.text(
        x + w / 2, 204, sub, ha="center", va="center", fontsize=12.5, color="#475569"
    )


def box(
    x: float,
    y: float,
    w: float,
    h: float,
    title: str,
    body: str,
    kind: str,
    new: bool = False,
) -> None:
    ax.add_patch(
        FancyBboxPatch(
            (x, y),
            w,
            h,
            boxstyle="round,pad=0,rounding_size=12",
            fc=FILL[kind],
            ec=RED if new else LINE,
            lw=3 if new else 1.8,
        )
    )
    ax.text(
        x + w / 2,
        y + 40,
        title,
        ha="center",
        va="center",
        fontsize=14.5,
        fontweight="bold",
        color="#0f172a",
    )
    ax.text(
        x + 22,
        y + 72,
        body,
        ha="left",
        va="top",
        fontsize=11.6,
        color=INK,
        linespacing=1.55,
    )
    if new:
        ax.text(
            x + w - 12,
            y + 18,
            "NOWE",
            ha="right",
            va="center",
            fontsize=10,
            fontweight="bold",
            color=RED,
        )


def arrow(
    points: list[tuple[float, float]],
    label: str = "",
    at: tuple[float, float] | None = None,
    ha: str = "left",
    rot: float = 0,
) -> None:
    for a, b in zip(points[:-2], points[1:-1], strict=False):
        ax.plot([a[0], b[0]], [a[1], b[1]], color=LINE, lw=2.2, solid_capstyle="butt")
    ax.add_patch(
        FancyArrowPatch(
            points[-2],
            points[-1],
            arrowstyle="-|>",
            mutation_scale=22,
            color=LINE,
            lw=2.2,
            shrinkA=0,
            shrinkB=0,
        )
    )
    if label and at is not None:
        ax.text(
            at[0],
            at[1],
            label,
            ha=ha,
            va="center",
            fontsize=11.5,
            color=LINE,
            rotation=rot,
            bbox={"fc": "white", "ec": "none", "pad": 1.5},
        )


ax.text(
    W / 2,
    45,
    "LNS + LLM — jak działa jeden przebieg",
    ha="center",
    va="center",
    fontsize=24,
    fontweight="bold",
    color="#0f172a",
)

# --- kolumna 1: pętla solvera ---
panel(50, 640, "Pętla solvera", "cały budżet (czas albo iteracje)", PANEL["a"])
box(
    87,
    248,
    566,
    210,
    "Solver + UCB",
    "UCB wybiera heurystykę z puli:\n"
    "ruchy ręczne + LNS (random/adaptive)\n"
    "+ LNS z wyborem od LLM\n"
    "wybrany LNS → operator (kolumna 3)\n"
    "kandydat → akceptacja SA",
    "solver",
)
box(
    87,
    520,
    566,
    250,
    "Punkt synchronizacji",
    "plan pierwszy raz wykonalny\n   (--llm-on-feasible)\n"
    "potem co N iteracji\n   (--llm-feasible-period)\n"
    "plan niewykonalny → LLM nie jest wołany\n"
    "   (LNS nie naprawia naruszeń twardych)",
    "solver",
)
box(
    87,
    835,
    566,
    255,
    "Statystyki wyboru fragmentu",
    "na każdy chooser od LLM:\n"
    "wywołania (też nieudane),\n"
    "poprawy bieżącego planu,\n"
    "suma spadku kosztu\n"
    "→ pamięć przy kolejnym wywołaniu LLM",
    "data",
    new=True,
)
box(
    87,
    1150,
    566,
    205,
    "Strażnik (guard)",
    "wyjątek, timeout albo zły fragment\n"
    "→ nieudany ruch (nagroda 0)\n"
    "3 błędy → usunięcie z puli\n"
    "tylko kod LLM; odbudowa jest zaufana",
    "check",
)
arrow([(370, 458), (370, 520)], "stagnacja / wykonalny", (382, 489))

# --- kolumna 2: generator LLM ---
panel(
    720,
    760,
    "Generator LLM",
    "w punkcie synchronizacji, czas LLM poza budżetem",
    PANEL["b"],
)
box(
    750,
    248,
    340,
    255,
    "Diagnostyka",
    "koszt per ograniczenie\n"
    "najdroższe punkty miękkie\n   (violations.py)\n"
    "dni, zasoby zajęte\n   w każdym slocie",
    "data",
)
box(
    1115,
    248,
    340,
    255,
    "Pamięć (--llm-memory)",
    "od 2. wywołania:\n"
    "najlepszy, najgorszy (≥100\n   wywołań) i ostatni chooser\n"
    "kod + % popraw + śr. spadek\n   (ze statystyk pętli, kol. 1)",
    "data",
    new=True,
)
box(
    750,
    560,
    705,
    195,
    "Prompt frag / seed",
    "jak działa odbudowa (dni fragmentu, bez kolizji, B&B)\n"
    "seed: „zwróć 1–8 lekcji-ziaren”  ·  frag: „zwróć ≤40 lekcji”\n"
    "z pamięcią: „co odróżnia lepsze? napisz poprawioną wersję”",
    "llm",
)
box(915, 805, 375, 100, "DeepSeek-R1", "", "llm")
box(
    750,
    955,
    705,
    175,
    "Walidacja 4-stopniowa",
    "1 analiza statyczna · 2–3 podproces ×5: różne indeksy\n"
    "   przesuwalnych lekcji, wejście nietknięte\n"
    "4 LNS z tym wyborem przebudowuje plan ≥1 raz na 30",
    "check",
)
box(
    750,
    1180,
    705,
    175,
    "Do puli",
    "heurystyka seed_llm_* / lns_llm_* (operator LNS + chooser)\n"
    "owinięta w strażnika, Q startowe z najlepszego Q\n"
    "pliki: kod, replay, cache odpowiedzi",
    "check",
)
arrow([(920, 503), (920, 560)])
arrow([(1285, 503), (1285, 560)])
arrow([(1102, 755), (1102, 805)])
arrow([(1102, 905), (1102, 955)], "kod Pythona", (1114, 930))
arrow([(1102, 1130), (1102, 1180)])
# punkt synchronizacji → diagnostyka i pamięć
arrow(
    [(653, 600), (712, 600), (712, 228), (920, 228), (920, 248)],
    "stan planu",
    (712, 420),
    ha="center",
    rot=90,
)
arrow([(1090, 228), (1285, 228), (1285, 248)])
# do puli → solver
arrow(
    [(750, 1268), (700, 1268), (700, 420), (653, 420)],
    "nowa heurystyka w puli",
    (700, 1050),
    ha="center",
    rot=90,
)

# --- kolumna 3: operator LNS ---
panel(1513, 665, "Operator LNS", "jedno wywołanie, gdy UCB go wybierze", PANEL["c"])
box(
    1543,
    248,
    605,
    270,
    "1. Wybór fragmentu",
    "random: 4 zasoby (waga = koszt) × 2 dni, ≤16 lekcji\n"
    "adaptive: to samo, limit k = 8–24 lekcji\n"
    "seed: ziarna od LLM → grow_fragment\n"
    "   (≤2 dni, ≤16 lekcji o wspólnych zasobach)\n"
    "frag: cały fragment od LLM (≤40 lekcji)",
    "llm",
)
box(1543, 575, 605, 130, "2. Burzenie", "lekcje fragmentu tracą czas startu", "solver")
box(
    1543,
    760,
    605,
    230,
    "3. Odbudowa: B&B",
    "dokładne przeszukanie z nawrotami,\n"
    "tylko w dniach fragmentu, bez kolizji\n"
    "odcinanie: LB z ClusterBusyTimes + LimitIdleTimes\n"
    "budżet w węzłach (≤5000, ≤50 ułożeń)\n"
    "   → wynik zależy tylko od seeda",
    "check",
)
box(
    1543,
    1045,
    605,
    145,
    "4. Wynik",
    "najlepsze ułożenie o koszcie ≤ bieżący → kandydat\n"
    "nic lepszego / plan niewykonalny → ValueError",
    "solver",
)
box(
    1543,
    1245,
    605,
    110,
    "Z powrotem do pętli",
    "koszt przyrostowo · SA decyduje o akceptacji",
    "plain",
)
arrow([(1845, 518), (1845, 575)], "indeksy lekcji", (1857, 546))
arrow([(1845, 705), (1845, 760)])
arrow([(1845, 990), (1845, 1045)])
arrow([(1845, 1190), (1845, 1245)])

# --- legenda ---
legend = [
    ("solver / pętla", FILL["solver"], LINE),
    ("dane / statystyki", FILL["data"], LINE),
    ("LLM / wybór fragmentu", FILL["llm"], LINE),
    ("walidacja / kod zaufany", FILL["check"], LINE),
    ("nowe: pamięć wyników (--llm-memory, domyślnie wyłączona)", "white", RED),
]
x = 62
for label, fc, ec in legend:
    ax.add_patch(
        FancyBboxPatch(
            (x, 1400),
            46,
            28,
            boxstyle="square,pad=0",
            fc=fc,
            ec=ec,
            lw=3 if ec == RED else 1.5,
        )
    )
    ax.text(x + 58, 1414, label, va="center", fontsize=12, color=INK)
    x += 58 + 11 * len(label) + 60

OUT.parent.mkdir(parents=True, exist_ok=True)
fig.savefig(OUT, dpi=100, facecolor="white")
print(f"Zapisano {OUT}")
