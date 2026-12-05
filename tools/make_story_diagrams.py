"""Draw the README story: seven turns of one conversation, one picture each.

    python tools/make_story_diagrams.py           # write docs/images/story-turn-N[-animated].svg
    python tools/make_story_diagrams.py --check   # fail if the files on disk are out of date
    python tools/make_story_diagrams.py --llm     # also ask the real model at turn 5 (.env.local)

The story is routed by the real ThreadRouter, and every placement drawn is
checked against what the router actually decides: if a routing change moves a
message, this script fails instead of drawing something untrue.

Two files per turn:

- story-turn-N.svg: the final state, a still image.
- story-turn-N-animated.svg: the same picture built up step by step, pure SVG
  and CSS keyframes (no JavaScript, so GitHub and PyPI animate it). Stored
  messages start grey. Then, about 0.6 s apart: each connector of the branch
  sent to the LLM is drawn and each of its messages turns blue while the
  history counter counts up; the branches left out are dimmed; the routing
  decision appears (with the LLM check at turn 5); the new message and its
  reply arrive. All elements share one 12 s loop: the final state holds until
  about 11.2 s, then everything resets. With prefers-reduced-motion the still
  final state is shown.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import textwrap
from dataclasses import dataclass, field
from html import escape
from pathlib import Path
from typing import Optional

from branchy import ConversationTree, ThreadRouter
from branchy.router import RoutingJudge

OUT_DIR = Path(__file__).resolve().parent.parent / "docs" / "images"

# ------------------------------------------------------------------ the story
# expect: (action, confidence, parent of the new message, history sent).
# Labels: U<n> is turn n's message, A<n> its reply.

STORY = [
    dict(
        user="How do I deploy my FastAPI app with Docker?",
        answer="Write a Dockerfile: start FROM python:3.12-slim, COPY requirements.txt and run pip "
               "install, COPY the app, then CMD [\"uvicorn\", \"main:app\", \"--host\", \"0.0.0.0\", "
               "\"--port\", \"8000\"]. Add a .dockerignore that excludes .git, __pycache__ and your "
               "virtualenv so the build context stays small. Build with docker build -t myapi . and "
               "run with docker run -p 8000:8000 myapi.",
        expect=("NEW", "FIRM", None, []),
        why="The first message starts a topic. There is nothing to send as history yet.",
    ),
    dict(
        user="How do I add a healthcheck to the container?",
        answer="Add a /health endpoint to the FastAPI app that returns 200, then add HEALTHCHECK "
               "--interval=30s --timeout=3s CMD curl -f http://localhost:8000/health || exit 1 to the "
               "Dockerfile. Install curl in the image, or use a small python -c request instead. "
               "docker ps then shows the container as healthy or unhealthy.",
        expect=("CONTINUE", "FIRM", "A1", ["U1", "A1"]),
        why="Same subject as the last answer: branchy grows the branch and sends it as history.",
    ),
    dict(
        user="Unrelated: can you suggest a 3-day beginner workout plan?",
        answer="Day 1: full-body strength with squats, push-ups and rows, 3 sets of 10. Day 2: 30 "
               "minutes of brisk walking or cycling plus stretching. Day 3: lunges, plank holds and "
               "dumbbell presses. Rest a day between sessions and add weight slowly.",
        expect=("NEW", "FIRM", None, []),
        why="“Unrelated:” and nothing in common with Docker: a new topic. The Docker "
            "messages stay stored, but none of them is sent.",
    ),
    dict(
        user="What port should uvicorn listen on inside the container?",
        answer="Inside the container uvicorn should bind to 0.0.0.0, not 127.0.0.1, on any port you "
               "choose; 8000 is the convention. Publish it with docker run -p 8000:8000, or map "
               "another host port such as -p 80:8000.",
        expect=("SWITCH", "FIRM", "A2", ["U1", "A1", "U2", "A2"]),
        why="Back to Docker: branchy resumes that topic where it stopped, after A2, and leaves "
            "the workout plan out.",
    ),
    dict(
        user="Going back to the .dockerignore, should I also exclude tests and the .env file?",
        answer="Yes: exclude .env so secrets never end up in the image, and exclude tests if the "
               "production image does not run them.",
        expect=("FORK", "TENTATIVE", "A1", ["U1", "A1"]),
        llm_answer="C",  # what gpt-5.4-mini answered (run with --llm to ask again)
        why="“Going back to the .dockerignore” points at A1, not the latest answer. The "
            "rules are unsure, so your LLM is asked and agrees: a new branch starts at A1, "
            "without the healthcheck and port answers.",
    ),
    dict(
        user="why?",
        answer="Because .env usually holds secrets such as API keys. Everything in the build "
               "context can end up in an image layer, and anyone who pulls the image can read it.",
        reply_to="A5",
        expect=("CONTINUE", "FIRM", "A5", ["U1", "A1", "U5", "A5"]),
        why="A bare “why?” has no words to match, so the rules alone would start a new "
            "topic. Pass reply_to= to place a message yourself: no routing, no LLM call.",
    ),
    dict(
        user="Back to the workout plan: how long should each session be on day 1?",
        answer="About 45 minutes: a 5-minute warm-up, 3 sets of 10 squats, push-ups and rows with "
               "a minute of rest between sets, then 5 minutes of stretching.",
        expect=("SWITCH", "FIRM", "A3", ["U3", "A3"]),
        why="Naming the topic brings it back. However long the conversation grows, each reply "
            "gets only the branch it belongs to.",
    ),
]

# ------------------------------------------------------------------ routing


@dataclass
class TurnState:
    n: int
    user: str
    action: str
    confidence: str
    decided_by: str
    parent: Optional[str]            # label of the new message's parent
    history: list[str]               # labels sent as history, root first
    stored: list[str]                # labels stored before this turn
    llm: Optional[dict] = None       # turn 5: options and the pick
    texts: dict[str, str] = field(default_factory=dict)


def route_story(ask_llm: bool) -> tuple[list[TurnState], ConversationTree, dict[str, str]]:
    """Route the story with the real router; fail on any placement that
    differs from STORY's expectations. Returns each turn's state, the final
    tree and label -> message id."""
    tree, router, judge = ConversationTree(), ThreadRouter(), RoutingJudge()
    ids: dict[str, str] = {}
    client = None
    if ask_llm:
        from dotenv import load_dotenv

        from branchy.llm import LiteLLMClient

        load_dotenv(os.environ.get("ENV_FILE", ".env.local"))
        client = LiteLLMClient(os.environ["LLM_MODEL"], os.environ["LLM_API_KEY"],
                               os.environ.get("LLM_API_BASE"))
    turns = []
    for n, step in enumerate(STORY, 1):
        label = {v: k for k, v in ids.items()}
        reply_to = ids[step["reply_to"]] if "reply_to" in step else None
        if reply_to:
            # what the rules alone would do, for the picture's claim
            alone = router.route(tree, step["user"])
            if alone.action != "NEW":
                sys.exit(f"turn {n}: without reply_to the rules now give {alone.action}; "
                         "update the story text")
        d = router.route(tree, step["user"], reply_to=reply_to)
        llm = None
        if d.tentative:
            req = judge.prepare(tree, step["user"], d, router)
            if req is None or req.error:
                sys.exit(f"turn {n}: TENTATIVE but not reviewed ({req and req.error})")
            answer = step["llm_answer"]
            if client is not None:
                answer = asyncio.run(client.acomplete(req.messages))
                print(f"turn {n}: the LLM answered {answer!r}")
            final = judge.conclude(tree, d, router, req, answer=answer)
            if final.llm is None or final.llm.choice is None:
                sys.exit(f"turn {n}: the LLM answer {answer!r} was not understood")
            llm = dict(options=[label.get(o, "new topic") if o else "new topic"
                                for o in req.options],
                       choice=final.llm.choice, agreed=final.llm.agreed)
            d = final
        got = (d.action, d.confidence, label.get(d.target_message_id),
               [label[m.message_id] for m in tree.get_path_to_root(d.target_message_id)]
               if d.target_message_id else [])
        if got != step["expect"]:
            sys.exit(f"turn {n}: the router now gives {got}, the story expects "
                     f"{step['expect']}. Update STORY (and the text) before redrawing.")
        stored = sorted(ids, key=lambda k: (int(k[1:]), k[0] == "A"))
        uid = tree.add_message(step["user"], step["answer"], parent_message_id=d.target_message_id)
        ids[f"U{n}"] = uid
        ids[f"A{n}"] = tree.messages[uid].child_message_ids[0]
        turns.append(TurnState(n=n, user=step["user"], action=d.action, confidence=d.confidence,
                               decided_by=d.decided_by, parent=got[2], history=got[3],
                               stored=stored, llm=llm))
    for t in turns:
        t.texts = {k: tree.messages[v].content for k, v in ids.items()}
    return turns, tree, ids


# ------------------------------------------------------------------ layout

W, H = 940, 690
COL_X = [165, 470, 775]
ROW_Y = [162, 295, 428]          # top of a user box, by depth
BOX_W, BOX_H, PILL_W, PILL_H = 280, 58, 64, 26
ROOT = "root"                    # the "conversation" pill
ROOT_Y = 92

FONT = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, Arial, sans-serif"
INK, MUTED, LINE = "#1f2328", "#59636e", "#d0d7de"
GREY = dict(fill="#f6f8fa", stroke="#d0d7de", text="#6e7781")
BLUE = dict(fill="#dbeafe", stroke="#2563eb", text="#0b1f44")
NEW = dict(fill="#fff4e5", stroke="#ea580c", text="#1f2328")
BADGE = {
    "NEW": ("#dafbe1", "#1a7f37"), "CONTINUE": ("#ddf4ff", "#0969da"),
    "SWITCH": ("#fff8c5", "#9a6700"), "FORK": ("#fbefff", "#8250df"),
    "FIRM": ("#f6f8fa", "#59636e"), "TENTATIVE": ("#fff1e5", "#bc4c00"),
    "reply_to": ("#ffebe9", "#cf222e"),
}


def layout(tree: ConversationTree, ids: dict[str, str]) -> dict[str, tuple[int, int]]:
    """label -> (center x, top y). Each branch gets a column; a message sits
    in the column of its first child, so positions never move between turns."""
    label = {v: k for k, v in ids.items()}
    pos: dict[str, tuple[int, int]] = {}
    next_col = 0

    def place(user_id: str, depth: int) -> int:
        nonlocal next_col
        a = tree.messages[user_id].child_message_ids[0]
        kids = tree.messages[a].child_message_ids
        cols = [place(k, depth + 1) for k in kids]
        col = cols[0] if cols else next_col
        if not cols:
            next_col += 1
        pos[label[user_id]] = (COL_X[col], ROW_Y[depth])
        pos[label[a]] = (COL_X[col], ROW_Y[depth] + 74)
        return col

    for r in sorted(tree.get_root_messages(), key=lambda m: m.created_seq):
        place(r.message_id, 0)
    pos[ROOT] = (W // 2, ROOT_Y)
    return pos


def parent_label(lbl: str) -> str:
    """U<n>'s parent from the story; A<n>'s is U<n>."""
    n = int(lbl[1:])
    if lbl[0] == "A":
        return f"U{n}"
    return STORY[n - 1]["expect"][2] or ROOT


def connector(pos, lbl: str) -> str:
    """The path from lbl's parent (bottom) to lbl (top)."""
    p = parent_label(lbl)
    x1, y1 = pos[p]
    y1 += 26 if p == ROOT else (BOX_H if p[0] == "U" else PILL_H)
    x2, y2 = pos[lbl]
    my = (y1 + y2) / 2
    return f"M{x1} {y1} C{x1} {my} {x2} {my} {x2} {y2}"


def wrap(text: str, width: int) -> list[str]:
    return textwrap.wrap(text, width) or [""]


# ------------------------------------------------------------------ drawing


class Anim:
    """Collects per-element keyframes on the shared loop."""

    LOOP, HOLD, RESET, FADE = 12.0, 11.2, 11.6, 0.4

    def __init__(self, on: bool):
        self.on = on
        self.rules: list[str] = []
        self.count = 0

    @classmethod
    def pct(cls, t: float) -> str:
        return f"{max(0.0, min(100.0, t / cls.LOOP * 100)):.2f}%"

    def _add(self, frames: str) -> str:
        if not self.on:
            return ""
        self.count += 1
        name = f"k{self.count}"
        self.rules.append(f"@keyframes {name}{{{frames}}}")
        return f' class="a" style="animation-name:{name}"'

    def appear(self, t: float, final: float = 1.0) -> str:
        """Opacity 0 until t, `final` after t + FADE, reset at the loop's end."""
        p = self.pct
        return self._add(f"0%,{p(t)}{{opacity:0}}{p(t + self.FADE)},{p(self.HOLD)}"
                         f"{{opacity:{final}}}{p(self.RESET)},100%{{opacity:0}}")

    def draw(self, t: float) -> str:
        """A line drawn from its start (pathLength=1)."""
        p = self.pct
        return self._add(f"0%,{p(t)}{{stroke-dashoffset:1}}{p(t + self.FADE)},{p(self.HOLD)}"
                         f"{{stroke-dashoffset:0}}{p(self.RESET)},100%{{stroke-dashoffset:1}}")

    def dim(self, t: float, to: float) -> str:
        p = self.pct
        return self._add(f"0%,{p(t)}{{opacity:1}}{p(t + self.FADE)},{p(self.HOLD)}"
                         f"{{opacity:{to}}}{p(self.RESET)},100%{{opacity:1}}")

    def window(self, start: Optional[float], end: Optional[float]) -> str:
        """Visible (no fade) from start to end; None = the loop's start/hold."""
        p, e = self.pct, 0.02
        if start is None:   # visible at the start, and again after the reset
            return self._add(f"0%,{p(end - e)}{{opacity:1}}{p(end)},{p(self.RESET)}"
                             f"{{opacity:0}}{p(self.RESET + e)},100%{{opacity:1}}")
        if end is None:     # from start until the reset
            return self._add(f"0%,{p(start - e)}{{opacity:0}}{p(start)},{p(self.HOLD)}"
                             f"{{opacity:1}}{p(self.RESET)},100%{{opacity:0}}")
        return self._add(f"0%,{p(start - e)}{{opacity:0}}{p(start)},{p(end - e)}"
                         f"{{opacity:1}}{p(end)},100%{{opacity:0}}")

    def style(self) -> str:
        if not self.on:
            return ""
        return ("<style>.a{animation-duration:12s;animation-iteration-count:infinite;"
                "animation-timing-function:ease-in-out}"
                + "".join(self.rules)
                + "@media (prefers-reduced-motion: reduce){.a{animation:none!important}}</style>")


def text_w(s: str, size: float, bold: bool = False) -> float:
    """A rough width, enough to place badges and refuse overflow."""
    return len(s) * size * (0.6 if bold else 0.53)


def badge(x: float, y: float, word: str, kind: str) -> tuple[str, float]:
    bg, fg = BADGE[kind]
    w = text_w(word, 12, bold=True) + 20
    return (f'<rect x="{x:.0f}" y="{y}" width="{w:.0f}" height="24" rx="12" fill="{bg}"/>'
            f'<text x="{x + w / 2:.1f}" y="{y + 17}" font-size="12" font-weight="700" '
            f'text-anchor="middle" fill="{fg}">{escape(word)}</text>'), w


def node(pos, lbl: str, text: str, c: dict, extra: str = "", width: float = 1.5) -> str:
    x, y = pos[lbl]
    g = f"<g{extra}>"
    if lbl[0] == "U":
        lines = wrap(text, 32)
        if len(lines) > 3:
            sys.exit(f"{lbl}: the message needs {len(lines)} lines in its box (3 at most)")
        g += (f'<rect x="{x - BOX_W / 2}" y="{y}" width="{BOX_W}" height="{BOX_H}" rx="8" '
              f'fill="{c["fill"]}" stroke="{c["stroke"]}" stroke-width="{width}"/>'
              f'<text x="{x - BOX_W / 2 + 12}" y="{y + 20}" font-size="12" font-weight="700" '
              f'fill="{c["text"]}">{lbl}</text>')
        for i, line in enumerate(lines):
            g += (f'<text x="{x - BOX_W / 2 + 40}" y="{y + 20 + 15 * i}" font-size="13" '
                  f'fill="{c["text"]}">{escape(line)}</text>')
    else:
        g += (f'<rect x="{x - PILL_W / 2}" y="{y}" width="{PILL_W}" height="{PILL_H}" rx="8" '
              f'fill="{c["fill"]}" stroke="{c["stroke"]}" stroke-width="{width}"/>'
              f'<text x="{x}" y="{y + 17}" font-size="12" font-weight="700" text-anchor="middle" '
              f'fill="{c["text"]}">{lbl}</text>')
    return g + "</g>"


def line(d: str, color: str, width: float, extra: str = "", drawn: bool = False) -> str:
    dash = ' pathLength="1" stroke-dasharray="1" stroke-dashoffset="0"' if drawn else ""
    return (f'<path d="{d}" fill="none" stroke="{color}" stroke-width="{width}"'
            f'{dash}{extra}/>')


def render(turn: TurnState, turns: list[TurnState], pos, animated: bool) -> str:
    a = Anim(animated)
    step = STORY[turn.n - 1]
    new_u, new_a = f"U{turn.n}", f"A{turn.n}"
    sent = set(turn.history)
    left_out = [s for s in turn.stored if s not in sent]
    texts = turn.texts
    flat = len(turn.stored)
    out: list[str] = []

    # ---- timeline (seconds)
    t, STEP = 0.6, 0.6
    path_times: list[tuple[str, float, float]] = []   # label, line time, node time
    for lbl in turn.history:
        path_times.append((lbl, t, t + STEP))
        t += 2 * STEP
    count_times = [nt for _, _, nt in path_times]
    t_dim = t if left_out else None
    t += STEP if left_out else 0
    t_decide = t
    t += STEP
    t_llm = None
    if turn.llm:
        t_llm = t
        t += 2 * STEP
    t_new_line, t_new_u, t_new_a_line, t_new_a = t, t + STEP / 2, t + STEP, t + 1.5 * STEP
    if t_new_a + Anim.FADE > Anim.HOLD:
        sys.exit(f"turn {turn.n}: the timeline ({t_new_a + Anim.FADE:.1f} s) does not fit "
                 f"before the hold at {Anim.HOLD} s")

    # ---- header
    out.append(f'<text x="24" y="38" font-size="18" font-weight="700" fill="{INK}">Turn {turn.n}</text>')
    x = 100.0
    for word, kind in ([(turn.action, turn.action)]
                       + ([(f"reply_to={turn.parent}", "reply_to")] if turn.decided_by == "explicit"
                          else [(turn.confidence, turn.confidence)])):
        b, w = badge(x, 21, word, kind)
        out.append(b)
        x += w + 8
    quote = f"“{turn.user}”"
    if x + 8 + text_w(quote, 15) > W - 24:
        sys.exit(f"turn {turn.n}: the message is too long for the header")
    out.append(f'<text x="{x + 8:.0f}" y="38" font-size="15" fill="{INK}">{escape(quote)}</text>')
    for i, l in enumerate(wrap(step["why"], 128)):
        out.append(f'<text x="24" y="{64 + 17 * i}" font-size="13" fill="{MUTED}">{escape(l)}</text>')

    # ---- tree: root pill, grey stored messages and connectors
    rx, ry = pos[ROOT]
    out.append(f'<rect x="{rx - 56}" y="{ry}" width="112" height="26" rx="13" fill="#f6f8fa" '
               f'stroke="{LINE}"/><text x="{rx}" y="{ry + 17}" font-size="12" '
               f'text-anchor="middle" fill="{MUTED}">conversation</text>')
    dim_attr = a.dim(t_dim, 0.45) if t_dim is not None else ""
    dim_static = "" if animated or t_dim is None else ' opacity="0.45"'
    def grey(labels):
        return ("".join(line(connector(pos, l), LINE, 1.5) for l in labels)
                + "".join(node(pos, l, texts[l], GREY) for l in labels))

    # the sent messages stay; the left-out ones (and their connectors) dim
    out.append(f"<g>{grey([l for l in turn.stored if l in sent])}</g>")
    out.append(f"<g{dim_attr}{dim_static}>{grey(left_out)}</g>")

    # ---- the branch sent as history: blue, over the grey
    for lbl, lt, nt in path_times:
        out.append(line(connector(pos, lbl), BLUE["stroke"], 2.5,
                        a.draw(lt), drawn=animated))
        out.append(node(pos, lbl, texts[lbl], BLUE, a.appear(nt)))

    # ---- the new message and its reply
    out.append(line(connector(pos, new_u), NEW["stroke"], 2.5, a.draw(t_new_line), drawn=animated))
    out.append(node(pos, new_u, texts[new_u], NEW, a.appear(t_new_u), width=2.5))
    out.append(line(connector(pos, new_a), NEW["stroke"], 2.5, a.draw(t_new_a_line), drawn=animated))
    out.append(node(pos, new_a, texts[new_a], NEW, a.appear(t_new_a), width=2.5))

    # ---- footer left: the history counter
    chars = sum(len(texts[l]) for l in turn.history)
    flat_chars = sum(len(texts[l]) for l in turn.stored)
    fy = 572
    counts = list(range(len(turn.history) + 1))
    for k in counts:
        if animated:
            start = None if k == 0 else count_times[k - 1]
            end = None if k == counts[-1] else count_times[k]
            vis = a.window(start, end) if counts[-1] else ""
            base = "" if k == counts[-1] else ' opacity="0"'
        else:
            if k != counts[-1]:
                continue
            vis = base = ""
        out.append(f'<text x="24" y="{fy}" font-size="15" font-weight="600" fill="{INK}"'
                   f'{base}{vis}>History sent to the LLM: '
                   + (f'{k} of {flat} messages' if flat else 'none') + '</text>')
    if flat:
        sub = (f"{chars:,} of {flat_chars:,} characters. A flat transcript would send all "
               f"{flat}.")
    else:
        sub = "Nothing is stored yet."
    totals = a.appear(t_decide)  # with the decision, once the counter has stopped
    out.append(f'<text x="24" y="{fy + 21}" font-size="13" fill="{MUTED}"{totals}>'
               f'{escape(sub)}</text>')
    if turn.n == len(STORY):
        total = sum(len(x.history) for x in turns)
        total_flat = sum(len(x.stored) for x in turns)
        out.append(f'<text x="24" y="{fy + 42}" font-size="13" font-weight="600" fill="{INK}"'
                   f'{a.appear(t_decide)}>'
                   f'Over all {len(turns)} turns: {total} history messages sent instead of '
                   f'{total_flat}.</text>')

    # ---- footer right: how the placement was decided
    cx, cy, cw = 540, 548, 376
    if turn.decided_by == "explicit":
        lines = [(f"Placed by you with reply_to={turn.parent}.", INK, 600),
                 ("No routing and no LLM call.", MUTED, 400)]
    elif turn.llm:
        opts = ", ".join(f"{chr(65 + i)} = {o}" for i, o in enumerate(turn.llm["options"]))
        lines = [("Rules: FORK at A1, but unsure (TENTATIVE).", INK, 600)]
        llm_lines = [(f"Your LLM is asked: {opts}.", MUTED, 400),
                     (f"It answers {turn.llm['choice']}: A1. The fork stands.", INK, 600)]
    else:
        lines = [("Rules: sure (FIRM).", INK, 600),
                 ("No LLM call: placed in about 35 ms.", MUTED, 400)]
    box_h = 82 if turn.llm else 62
    body = (f'<rect x="{cx}" y="{cy}" width="{cw}" height="{box_h}" rx="8" fill="#ffffff" '
            f'stroke="{LINE}"/>')
    for i, (s, col, wt) in enumerate(lines):
        body += (f'<text x="{cx + 14}" y="{cy + 24 + 20 * i}" font-size="13" font-weight="{wt}" '
                 f'fill="{col}">{escape(s)}</text>')
    out.append(f"<g{a.appear(t_decide)}>{body}</g>")
    if turn.llm:
        for i, (s, col, wt) in enumerate(llm_lines):
            out.append(f'<text x="{cx + 14}" y="{cy + 44 + 20 * i}" font-size="13" '
                       f'font-weight="{wt}" fill="{col}"{a.appear(t_llm + i * STEP)}>'
                       f'{escape(s)}</text>')

    # ---- legend
    ly = H - 30
    lx = 24
    for c, word in ((BLUE, "sent to the LLM as history"), (NEW, "new message and its reply"),
                    (GREY, "stored, not sent")):
        out.append(f'<rect x="{lx}" y="{ly}" width="14" height="14" rx="3" fill="{c["fill"]}" '
                   f'stroke="{c["stroke"]}" stroke-width="1.5"/><text x="{lx + 20}" y="{ly + 11}" '
                   f'font-size="12" fill="{MUTED}">{word}</text>')
        lx += 20 + text_w(word, 12) + 28

    title = f"Turn {turn.n}: {turn.action}"
    desc = f"{turn.user} {step['why']}"
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" '
            f'viewBox="0 0 {W} {H}" font-family="{FONT}" role="img">'
            f"<title>{escape(title)}</title><desc>{escape(desc)}</desc>"
            + a.style()
            + f'<rect x="0.5" y="0.5" width="{W - 1}" height="{H - 1}" rx="12" fill="#ffffff" '
              f'stroke="{LINE}"/>'
            + "\n".join(out) + "\n</svg>\n")


def build(ask_llm: bool = False) -> dict[Path, str]:
    turns, tree, ids = route_story(ask_llm)
    pos = layout(tree, ids)
    files = {}
    for t in turns:
        files[OUT_DIR / f"story-turn-{t.n}.svg"] = render(t, turns, pos, animated=False)
        files[OUT_DIR / f"story-turn-{t.n}-animated.svg"] = render(t, turns, pos, animated=True)
    return files


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="fail if the files are out of date")
    ap.add_argument("--llm", action="store_true", help="ask the real model at turn 5")
    args = ap.parse_args()
    files = build(args.llm)
    if args.check:
        stale = [p.name for p, s in files.items()
                 if not p.exists() or p.read_text(encoding="utf-8") != s]
        if stale:
            sys.exit("out of date (run python tools/make_story_diagrams.py): " + ", ".join(stale))
        print(f"{len(files)} diagrams up to date")
        return
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for p, s in files.items():
        p.write_text(s, encoding="utf-8")
    print(f"wrote {len(files)} files to {OUT_DIR}")


if __name__ == "__main__":
    main()
