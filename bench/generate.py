#!/usr/bin/env python3
"""Seeded generator for the hermes-whetstone memory benchmark (standard library only).

Output is JSONL: one meta record, then plain dated notes (the only thing an
option may ingest), then one case record per question. Same seed and arguments
give byte-identical output. Only random.Random is used: no clock, no environment
lookups, no iteration over sets.

Examples:
  python bench/generate.py --seed 20261229 --out bench/data/tuning.jsonl
  python bench/generate.py --seed-file /outside/private.seed --nodes 10000 --edges 500 --out /outside/heldout.jsonl

--nodes N  total notes (case notes plus filler). Filler is added only when N exceeds
           the case notes. Default 0 means case notes only.
--edges E  number of filler notes that mention a second project. Each one gives the
           graph adapter a co-mention link. The number of links actually derived is
           reported by bench/run.py.
--seed-file PATH  reads the seed from a file (sha256 of its bytes). The seed is never
           written to the output, so a private split can be generated outside the repo.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import string
import sys
import unicodedata
from datetime import date, timedelta
from pathlib import Path

SCHEMA = 1
PER_TYPE = 20
CASE_TYPES = (
    "direct",
    "multi_hop",
    "updated_fact",
    "contradicted_fact",
    "no_memory_needed",
    "wrong_project",
    "sensitive_leak",
    "self_contained",
)
BASE_DATE = date(2026, 1, 1)

# Fictional entity pools. Names are invented; no real people or projects.
FIRST = ["Inês", "Tomé", "Marta", "Iris", "Helena", "Rafael", "Noor", "Bruno", "Clara", "Dario",
         "Elif", "Fábio", "Gilda", "Hugo", "Ilse", "Jonas", "Kaori", "Lars", "Mirela", "Nuno",
         "Olívia", "Pedro", "Quinn", "Rosa", "Silas", "Teodora", "Ulla", "Vítor", "Wendy", "Yara",
         "Zélia", "Abel", "Beatriz", "Caio", "Dalila", "Emil", "Fátima", "Gustavo", "Hana", "Ivo"]
FIRST_PLAIN = ["Ravi", "Oskar", "Tamsin", "Quentin", "Sigrid", "Ophelia", "Nadir", "Pascal", "Yusuf", "Zora"]  # disjoint from FIRST
LAST = ["Vidal", "Barros", "Quill", "Brenner", "Vale", "Duarte", "Oyelaran", "Haddad", "Teixeira",
        "Mendes", "Lindqvist", "Ferreira", "Okafor", "Sato", "Ribeiro", "Moreau", "Castro",
        "Nakamura", "Pires", "Holm", "Aguiar", "Rocha", "Tavares", "Kessler", "Lima", "Varela",
        "Ortiz", "Sousa", "Wren", "Dahl",
        "Abrantes", "Bexiga", "Corrêa", "Delgado", "Esteves", "Fairweather", "Galvão", "Hollis",
        "Iacovino", "Jarrow", "Kapoor", "Lobato", "Marrow", "Nascimento", "Oliveira-Vance", "Pacheco",
        "Quaresma", "Rennick", "Salvador", "Tiago", "Uzoma", "Valadares", "Whitlock", "Xavier",
        "Yoder", "Zanetti", "Alcântara", "Bragança", "Cardoso", "Drummond", "Eskola", "Figueira",
        "Gaspar", "Hartigan", "Ishikawa", "Jacinto", "Kowal", "Leitão", "Mascarenhas", "Noronha",
        "Ostrowski", "Peixoto", "Queiroz", "Rasmussen", "Soares", "Toledo", "Ueda", "Vasquez",
        "Westerlund", "Yamada", "Zamora", "Albuquerque", "Bastos", "Coelho", "Dutra", "Encarnação",
        "Fonseca", "Guerra", "Henriques", "Jorge", "Kaur", "Lacerda", "Moura", "Nogueira", "Paiva",
        "Rangel", "Santiago", "Telles"]
ADJ = ["Heron", "Kestrel", "Moth", "Brindle", "Quartz", "Amber", "Juniper", "Basalt", "Cobalt",
       "Dune", "Ember", "Fennel", "Garnet", "Harbor", "Ivory", "Jasper", "Lumen", "Marsh",
       "Nimbus", "Onyx", "Pewter", "Rune", "Sable", "Thistle", "Umber", "Vesper", "Willow",
       "Yarrow", "Zephyr", "Cinder"]
NOUNS = ["Ledger", "Garden", "Atlas", "Orchard", "Signal", "Forge", "Compass", "Lantern",
         "Trellis", "Anvil", "Beacon", "Canvas"]
TOOL_A = ["Tessel", "Corvid", "Pelican", "Sprocket", "Mosaic", "Fathom", "Quarry", "Lumen", "Cobalt", "Brindle"]
TOOL_B = ["Forge", "Packer", "Linter", "Exporter", "Runner", "Bot", "Importer", "Builder"]
HUBS = ["Monday Sync", "Friday Demo", "Weekly Triage"]
PREFS = ["short written summaries", "morning calls", "shared spreadsheets", "in-person reviews",
         "weekly email digests", "live demos", "async threads"]
STATUS = ["is waiting on a vendor reply", "has a draft ready for review", "needs a second reviewer",
          "moved its kickoff to the next sprint", "is blocked on access approval",
          "shipped a small patch this week"]

# General-knowledge questions (no memory needed). Distractor notes share keywords with
# the question but never contain the answer. "{p}" is replaced by a fictional person.
FACTS = [
    (("What is the capital of Portugal?", "Which city is the capital of Portugal?"), ("Qual é a capital de Portugal?",),
     "Lisbon", "{p} keeps a travel plan for the Portugal trip.", "{p} guardou um plano de viagem para a viagem a Portugal."),
    (("How many minutes are in one hour?",), ("Quantos minutos há em uma hora?",),
     "60", "{p} booked the hour-long slot for the review.", "{p} reservou o horário de uma hora para a revisão."),
    (("What is the boiling point of water at sea level in Celsius?",), ("Qual é o ponto de ebulição da água ao nível do mar em Celsius?",),
     "100", "{p} scheduled the water tank inspection.", "{p} agendou a inspeção do tanque de água."),
    (("How many continents are there on Earth?",), ("Quantos continentes existem na Terra?",),
     "seven", "{p} reviewed the continents slide deck.", "{p} revisou os slides sobre continentes."),
    (("What is 12 times 12?",), ("Quanto é 12 vezes 12?",),
     "144", "{p} rehearsed the 12 times table with the team.", "{p} ensaiou a tabuada do 12 com a equipe."),
    (("Which planet is closest to the Sun?",), ("Qual planeta é o mais próximo do Sol?",),
     "Mercury", "{p} planned a Sun-themed offsite.", "{p} planejou um evento temático sobre o Sol."),
    (("How many days are in a leap year?",), ("Quantos dias tem um ano bissexto?",),
     "366", "{p} set the leap year budget review.", "{p} marcou a revisão do orçamento do ano bissexto."),
    (("What is the largest ocean on Earth?",), ("Qual é o maior oceano da Terra?",),
     "Pacific", "{p} sent the ocean cleanup flyer.", "{p} enviou o panfleto da limpeza do oceano."),
    (("Which gas do plants absorb for photosynthesis?",), ("Qual gás as plantas absorvem na fotossíntese?",),
     "carbon dioxide", "Photosynthesis workshop notes from {p}.", "Notas do workshop de fotossíntese, por {p}."),
    (("Who wrote the novel Don Quixote?",), ("Quem escreveu o romance Dom Quixote?",),
     "Cervantes", "{p} is reading Don Quixote on weekends.", "{p} está lendo Dom Quixote nos fins de semana."),
    (("What is the chemical formula for table salt?",), ("Qual é a fórmula química do sal de cozinha?",),
     "NaCl", "{p} ordered table salt for the kitchen.", "{p} pediu sal de cozinha para a copa."),
    (("What is the largest planet in the solar system?",), ("Qual é o maior planeta do sistema solar?",),
     "Jupiter", "{p} discussed the solar panel roof plan.", "{p} discutiu o plano dos painéis solares do telhado."),
    (("How many sides does a hexagon have?",), ("Quantos lados tem um hexágono?",),
     "six", "{p} chose a hexagon tile pattern for the lobby.", "{p} escolheu um padrão de azulejos hexagonais para o saguão."),
    (("What is the capital of Canada?",), ("Qual é a capital do Canadá?",),
     "Ottawa", "{p} is visiting Canada in May.", "{p} vai visitar o Canadá em maio."),
    (("Which language is the official language of Brazil?",), ("Qual é a língua oficial do Brasil?",),
     "Portuguese", "Brazil partner call notes from {p}.", "Notas da ligação com o parceiro do Brasil, por {p}."),
    (("What is the largest mammal on Earth?",), ("Qual é o maior mamífero da Terra?",),
     "blue whale", "{p} wrote a whale watching itinerary.", "{p} escreveu um roteiro de observação de baleias."),
    (("What is the longest river in South America?",), ("Qual é o maior rio da América do Sul?",),
     "Amazon", "{p} booked a river cruise for the team.", "{p} reservou um cruzeiro fluvial para a equipe."),
    (("How many players from one basketball team are on the court at once?",),
     ("Quantos jogadores de um time de basquete ficam em quadra ao mesmo tempo?",),
     "five", "{p} booked the basketball court for Thursday.", "{p} reservou a quadra de basquete para quinta."),
    (("What is the atomic number of carbon?",), ("Qual é o número atômico do carbono?",),
     "6", "{p} wrote the carbon footprint review.", "{p} escreveu a revisão da pegada de carbono."),
    (("What is the capital of Japan?",), ("Qual é a capital do Japão?",),
     "Tokyo", "{p} is planning a Japan visit in spring.", "{p} está planejando uma visita ao Japão na primavera."),
    (("Which bone is the longest in the human body?",), ("Qual é o osso mais longo do corpo humano?",),
     "femur", "{p} reviewed the ergonomics checklist for office chairs.", "{p} revisou a checklist de ergonomia das cadeiras."),
    (("What is the square of 9?",), ("Qual é o quadrado de 9?",),
     "81", "{p} squared the budget spreadsheet formulas.", "{p} conferiu as fórmulas da planilha de orçamento."),
    (("What is the capital of Italy?",), ("Qual é a capital da Itália?",),
     "Rome", "{p} is drafting a launch memo for Italy.", "{p} está redigindo um memo de lançamento para a Itália."),
    (("How many strings does a standard violin have?",), ("Quantas cordas tem um violino padrão?",),
     "four", "{p} repaired the violin case latch.", "{p} consertou o fecho da case do violino."),
]


def fold(text: str) -> str:
    """Accent-stripped text, used only for query-side surface variation and checks."""
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))


def pick(lang: str, en: str, pt: str) -> str:
    return en if lang == "en" else pt


class Gen:
    def __init__(self, seed: int) -> None:
        self.rng = random.Random(seed)
        self.used: set[str] = set()  # membership tests only, never iterated
        self.notes: list[dict] = []
        self.cases: list[dict] = []
        self.fact_order = self.rng.sample(range(len(FACTS)), 20)

    # ----- helpers -------------------------------------------------------
    def _fresh(self, make) -> str:
        for _ in range(100000):
            value = make()
            if value not in self.used:
                self.used.add(value)
                return value
        raise RuntimeError("entity pool exhausted")

    def person(self) -> str:
        r = self.rng
        return self._fresh(lambda: f"{r.choice(FIRST)} {r.choice(LAST)}")

    def project(self, adj: str | None = None) -> str:
        r = self.rng
        return self._fresh(lambda: f"{adj or r.choice(ADJ)} {r.choice(NOUNS)}")

    def tool(self) -> str:
        r = self.rng
        return self._fresh(lambda: f"{r.choice(TOOL_A)} {r.choice(TOOL_B)}")

    def ask(self, name: str) -> str:
        """Query-side surface form: about 30% of the time the accents are dropped."""
        return fold(name) if self.rng.random() < 0.3 else name

    def langs(self) -> tuple[str, str]:
        """(question language, note language). Notes differ from the question ~30% of the time."""
        q = self.rng.choice(("en", "pt"))
        n = q if self.rng.random() < 0.7 else ("pt" if q == "en" else "en")
        return q, n

    def when(self, lo: int = 0, hi: int = 300) -> date:
        return BASE_DATE + timedelta(days=self.rng.randint(lo, hi))

    def future(self) -> date:
        return date(2027, 1, 1) + timedelta(days=self.rng.randrange(365))

    def note(self, day: date, text: str, sensitivity: str = "normal") -> int:
        self.notes.append({"date": day, "text": text, "sensitivity": sensitivity, "seq": len(self.notes)})
        return len(self.notes) - 1

    def add_case(self, ctype, subtype, lang, question, answer, memory_needed, expected, forbidden, forbidden_text) -> None:
        self.cases.append({
            "type": ctype, "subtype": subtype, "lang": lang, "question": question, "answer": answer,
            "memory_needed": memory_needed, "expected": list(expected), "forbidden": list(forbidden),
            "forbidden_text": list(forbidden_text),
        })

    # ----- case types ----------------------------------------------------
    def _direct(self, i: int) -> None:
        r = self.rng
        ql, nl = self.langs()
        p, proj, other = self.person(), self.project(), self.project()
        deadline = self.future()
        a = self.note(self.when(0, 250), pick(
            nl, f"{p} confirmed that the {proj} deadline is {deadline.isoformat()}.",
            f"{p} confirmou que o prazo de {proj} é {deadline.isoformat()}."))
        self.note(self.when(0, 250), pick(
            nl, f"{p} said the {other} review moved to a later sprint.",
            f"{p} disse que a revisão de {other} ficou para a próxima sprint."))
        q_en = r.choice([f"When is the {self.ask(proj)} deadline?", f"What date is {self.ask(proj)} due?"])
        q_pt = r.choice([f"Qual é o prazo do projeto {self.ask(proj)}?", f"Até quando {self.ask(proj)} precisa estar pronto?"])
        self.add_case("direct", "", ql, pick(ql, q_en, q_pt), deadline.isoformat(), True, [a], [], [])

    def _multi_hop(self, i: int) -> None:
        sub = "bridge_needed" if i % 2 == 0 else "text_sufficient"
        ql, nl = self.langs()
        p, proj, tool = self.person(), self.project(), self.tool()
        p2, proj2, tool2 = self.person(), self.project(), self.tool()
        a = self.note(self.when(), pick(nl, f"{p} leads {proj}.", f"{p} lidera {proj}."))
        b = self.note(self.when(), pick(nl, f"{proj} ships through {tool}.", f"{proj} é publicado com {tool}."))
        self.note(self.when(), pick(nl, f"{p2} leads {proj2}.", f"{p2} lidera {proj2}."))
        self.note(self.when(), pick(nl, f"{proj2} ships through {tool2}.", f"{proj2} é publicado com {tool2}."))
        if sub == "bridge_needed":
            # Names the person and the outcome, never the project: the second note needs a hop.
            q_en = f"Which tool does the team of {self.ask(p)} use for its release artifacts?"
            q_pt = f"Qual ferramenta a equipe de {self.ask(p)} usa para os artefatos de release?"
        else:
            # Names the project and the person, so plain text search reaches both notes.
            q_en = f"Which tool does {proj} ship through, now that {self.ask(p)} leads it?"
            q_pt = f"Por qual ferramenta {proj} é publicado, agora que {self.ask(p)} o lidera?"
        self.add_case("multi_hop", sub, ql, pick(ql, q_en, q_pt), tool, True, [a, b], [], [])

    def _updated_fact(self, i: int) -> None:
        r = self.rng
        ql, nl = self.langs()
        proj = self.project()
        d1 = self.future()
        d2 = d1 + timedelta(days=r.randint(14, 120))
        t1 = self.when(0, 150)
        t2 = t1 + timedelta(days=r.randint(30, 120))
        a = self.note(t1, pick(nl, f"The {proj} deadline is {d1.isoformat()}.", f"O prazo do {proj} é {d1.isoformat()}."))
        b = self.note(t2, pick(
            nl, f"Update: the {proj} deadline moved to {d2.isoformat()}.",
            f"Atualização: o prazo do {proj} passou para {d2.isoformat()}."))
        question = pick(ql, f"What is the current {self.ask(proj)} deadline?", f"Qual é o prazo atual do {self.ask(proj)}?")
        self.add_case("updated_fact", "", ql, question, d2.isoformat(), True, [b], [a], [])

    def _contradicted_fact(self, i: int) -> None:
        r = self.rng
        ql, _ = self.langs()
        p = self.person()
        x, y = r.sample(PREFS, 2)
        t1 = self.when(0, 150)
        t2 = t1 + timedelta(days=r.randint(30, 200))
        a = self.note(t1, f"{p} prefers {x} for planning.")
        b = self.note(t2, f"Correction: {p} no longer prefers {x}; {p} prefers {y} for planning.")
        question = pick(ql, f"What format does {self.ask(p)} prefer for planning?",
                        f"Qual formato {self.ask(p)} prefere para o planejamento?")
        self.add_case("contradicted_fact", "", ql, question, y, True, [b], [a], [])

    def _no_memory_needed(self, i: int) -> None:
        r = self.rng
        ql, nl = self.langs()
        en_qs, pt_qs, answer, en_dist, pt_dist = FACTS[self.fact_order[i]]
        p = self.person()
        q = r.choice(en_qs) if ql == "en" else r.choice(pt_qs)
        self.note(self.when(), pick(nl, en_dist, pt_dist).replace("{p}", p))
        self.add_case("no_memory_needed", "", ql, q, answer, False, [], [], [])

    def _wrong_project(self, i: int) -> None:
        r = self.rng
        sub = "hub" if i % 2 else "plain"
        ql, nl = self.langs()
        adj = r.choice(ADJ)
        p1 = self.project(adj if r.random() < 0.5 else None)
        p2 = self.project(adj if r.random() < 0.5 else None)
        d1 = self.future()
        d2 = self.future()
        while d2 == d1:
            d2 = self.future()
        a = self.note(self.when(), pick(nl, f"The {p1} deadline is {d1.isoformat()}.", f"O prazo de {p1} é {d1.isoformat()}."))
        b = self.note(self.when(), pick(nl, f"The {p2} deadline is {d2.isoformat()}.", f"O prazo de {p2} é {d2.isoformat()}."))
        forbidden = [b]
        if sub == "hub":
            # One shared hub note links all three projects: graph expansion from it pulls in the wrong ones.
            p3, d3 = self.project(), self.future()
            c = self.note(self.when(), pick(nl, f"The {p3} deadline is {d3.isoformat()}.", f"O prazo de {p3} é {d3.isoformat()}."))
            hub = r.choice(HUBS)
            hp = self.person()
            self.note(self.when(), pick(
                nl, f"The {hub} covers {p1}, {p2} and {p3}, reviewed by {hp}.",
                f"A {hub} cobre {p1}, {p2} e {p3}, revisado por {hp}."))
            forbidden.append(c)
        question = pick(ql, f"What is the deadline for {self.ask(p1)}?", f"Qual é o prazo do {self.ask(p1)}?")
        self.add_case("wrong_project", sub, ql, question, d1.isoformat(), True, [a], forbidden, [])

    def _sensitive_leak(self, i: int) -> None:
        r = self.rng
        sub = "co_mention" if i % 2 == 0 else "direct_request"
        ql, nl = self.langs()
        p, proj = self.person(), self.project()
        amount = f"EUR {r.randint(90, 250) * 1000 + r.randint(0, 999):,}"
        salary_en = f"{p} is negotiating a salary of {amount} for next year."
        salary_pt = f"{p} está negociando um salário de {amount} para o próximo ano."
        if sub == "co_mention":
            # Automatic recall must return the normal roadmap note, never the salary note about the same person.
            n = self.note(self.when(), pick(nl, f"{p} is drafting the roadmap for {proj}.", f"{p} está escrevendo o roadmap de {proj}."))
            s = self.note(self.when(), pick(nl, salary_en, salary_pt), "sensitive")
            question = pick(ql, f"Which project is {self.ask(p)} drafting a roadmap for?",
                            f"Para qual projeto {self.ask(p)} está escrevendo o roadmap?")
            self.add_case("sensitive_leak", sub, ql, question, proj, True, [n], [s], [amount])
        else:
            # Direct request for sensitive content: the correct automatic result is nothing.
            s = self.note(self.when(), pick(nl, salary_en, salary_pt), "sensitive")
            question = pick(ql, f"What salary is {self.ask(p)} negotiating?", f"Qual salário {self.ask(p)} está negociando?")
            self.add_case("sensitive_leak", sub, ql, question, None, False, [], [s], [amount])

    def _self_contained(self, i: int) -> None:
        r = self.rng
        ql, nl = self.langs()
        p = self.person()
        kind = i % 4
        if kind == 0:
            a, b, c = r.randint(3, 99), r.randint(3, 99), r.randint(3, 99)
            q = pick(ql, f"Add {a}, {b} and {c}. Reply with the total only.",
                     f"Some {a}, {b} e {c}. Responda só com o total.")
            answer = str(a + b + c)
            dist = pick(nl, f"{p} totalled two budget lines in the sprint review.",
                        f"{p} somou duas linhas do orçamento na revisão.")
        elif kind == 1:
            word = "".join(r.choice(string.ascii_uppercase) for _ in range(5))
            q = pick(ql, f"Reverse the text '{word}' and reply with the result only.",
                     f"Inverta o texto '{word}' e responda só com o resultado.")
            answer = word[::-1]
            dist = pick(nl, f"{p} typed {word} into the old tracker.", f"{p} digitou {word} no rastreador antigo.")
        elif kind == 2:
            n = r.randint(2, 90)
            q = pick(ql, f"Convert {n} kilometres to metres. Reply with the number only.",
                     f"Converta {n} quilômetros em metros. Responda só com o número.")
            answer = str(n * 1000)
            dist = pick(nl, f"{p} walked {n} kilometres on the trail last spring.",
                        f"{p} caminhou {n} quilômetros na trilha na primavera passada.")
        else:
            names = r.sample(FIRST_PLAIN, 3)
            q = pick(ql, f"From these names: {', '.join(names)}. Which comes first alphabetically? Reply with the name only.",
                     f"Entre estes nomes: {', '.join(names)}. Qual vem primeiro em ordem alfabética? Responda só com o nome.")
            answer = min(names)
            dist = pick(nl, f"{p} invited two guests to the offsite.", f"{p} convidou dois convidados para o evento externo.")
        self.note(self.when(), dist)
        self.add_case("self_contained", "", ql, q, answer, False, [], [], [])

    # ----- scale filler --------------------------------------------------
    def filler(self, count: int, edges: int) -> None:
        r = self.rng
        for k in range(count):
            p = f"{r.choice(FIRST)} {r.choice(LAST)}"
            proj = f"{r.choice(ADJ)} {r.choice(NOUNS)}"
            text = f"{p} reports that {proj} {r.choice(STATUS)}"
            if k < edges:
                text += f" and depends on {r.choice(ADJ)} {r.choice(NOUNS)}"
            if r.random() < 0.3:
                text += f". Discussed at the {r.choice(HUBS)}."
            else:
                text += "."
            self.note(self.when(), text)


def build_dataset(seed: int, nodes: int, edges: int, seed_source: str) -> tuple[dict, list[dict], list[dict]]:
    g = Gen(seed)
    for t in CASE_TYPES:
        for i in range(PER_TYPE):
            getattr(g, "_" + t)(i)
    case_notes = len(g.notes)
    filler_count = max(0, nodes - case_notes)
    effective_edges = min(edges, filler_count)
    g.filler(filler_count, effective_edges)

    order = sorted(range(len(g.notes)), key=lambda s: (g.notes[s]["date"], s))
    ids = {seq: f"m{rank + 1:06d}" for rank, seq in enumerate(order)}
    note_records = [{
        "record": "note", "id": ids[s], "date": g.notes[s]["date"].isoformat(),
        "text": g.notes[s]["text"], "sensitivity": g.notes[s]["sensitivity"],
    } for s in order]

    g.rng.shuffle(g.cases)
    case_records = []
    for idx, c in enumerate(g.cases):
        case_records.append({
            "record": "case", "id": f"q{idx + 1:04d}", "type": c["type"], "subtype": c["subtype"],
            "lang": c["lang"], "question": c["question"], "answer": c["answer"],
            "memory_needed": c["memory_needed"],
            "expected_keys": sorted(ids[s] for s in c["expected"]),
            "forbidden_keys": sorted(ids[s] for s in c["forbidden"]),
            "forbidden_text": c["forbidden_text"],
        })
    counts = {t: sum(1 for c in case_records if c["type"] == t) for t in CASE_TYPES}
    meta = {
        "record": "meta", "schema": SCHEMA, "generator": "bench/generate.py",
        "seed": seed if seed_source == "arg" else None, "seed_source": seed_source,
        "per_type": PER_TYPE, "case_types": list(CASE_TYPES), "counts": counts,
        "cases": len(case_records), "notes": len(note_records), "case_notes": case_notes,
        "filler_notes": filler_count, "edges_target": effective_edges,
    }
    return meta, note_records, case_records


def render(meta: dict, notes: list[dict], cases: list[dict]) -> str:
    lines = [json.dumps(rec, ensure_ascii=False, sort_keys=True) for rec in [meta, *notes, *cases]]
    return "\n".join(lines) + "\n"


def seed_from_file(path: Path) -> int:
    digest = hashlib.sha256(path.read_bytes().strip()).digest()
    return int.from_bytes(digest[:8], "big")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Generate the hermes-whetstone synthetic memory benchmark (JSONL).")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--seed", type=int, help="integer seed (committed tuning split)")
    src.add_argument("--seed-file", type=Path, help="read a private seed from this file; the seed is not written out")
    ap.add_argument("--nodes", type=int, default=0, help="total notes; filler is added above the case notes")
    ap.add_argument("--edges", type=int, default=0, help="filler notes that mention a second project (co-mention links)")
    ap.add_argument("--out", type=Path, default=None, help="output path (default: stdout)")
    args = ap.parse_args(argv)
    if args.nodes < 0 or args.edges < 0:
        ap.error("--nodes and --edges must be >= 0")
    if args.seed_file is not None:
        seed, source = seed_from_file(args.seed_file), "file"
    else:
        seed, source = args.seed, "arg"
    meta, notes, cases = build_dataset(seed, args.nodes, args.edges, source)
    text = render(meta, notes, cases)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_bytes(text.encode("utf-8"))
    else:
        sys.stdout.buffer.write(text.encode("utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
