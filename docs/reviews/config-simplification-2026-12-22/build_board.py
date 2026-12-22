# ruff: noqa: E501  (data file: card text and an inline HTML template)
"""Generate the review canvas from one data model.

Writes, next to this file:
  review-board.html  self-contained pannable board (open in any browser)
  review.canvas      JSON Canvas 1.0 (Obsidian and other canvas tools)

Run: python3 docs/reviews/config-simplification-2026-12-22/build_board.py
"""

from __future__ import annotations

import html
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_REL = "docs/reviews/config-simplification-2026-12-22"

COLUMNS = [
    ("q", "Owner's questions"),
    ("v", "Verified evidence"),
    ("t", "Cross-cutting themes"),
    ("p", "Paths (combinable)"),
    ("s", "Recommended sequence"),
    ("d", "Owner decisions"),
]

# kind -> colour (JSON Canvas preset 1-6 and HTML accent)
KINDS = {
    "question": ("6", "#7c5cff"),
    "bug": ("1", "#e5484d"),
    "evidence": ("2", "#f5a524"),
    "theme": ("5", "#2f9e9e"),
    "path": ("4", "#30a46c"),
    "hold": ("3", "#a1a1aa"),
    "phase": ("4", "#30a46c"),
    "decision": ("6", "#7c5cff"),
}

N = [
    # --- questions
    (
        "q1",
        "q",
        "question",
        "Conflicting configs are easy",
        "Excellent control, but easy to create conflicting configs on one machine or across the swarm. Guards? Simplify?",
        [],
    ),
    (
        "q2",
        "q",
        "question",
        "Learn the best models from data",
        "Collect real data and cache metrics: best working models over all time, recent history, per configuration and engine.",
        [],
    ),
    (
        "q3",
        "q",
        "question",
        "Swarm settings are complicated",
        "Managing swarm settings still feels complicated.",
        [],
    ),
    (
        "q4",
        "q",
        "question",
        "Consolidate coupled settings?",
        "Should settings that affect each other live on the same page(s), or not?",
        [],
    ),
    # --- verified evidence
    (
        "v1",
        "v",
        "bug",
        "V1 · Web Save reverts Mac/CLI edits",
        "Dashboard merges its patch onto the agent's in-memory config and writes the whole file. Edits saved to disk by macOS or the CLI since the agent started are lost. Discover, cloud Verify and peer Scan & save do the same.\nadmin.py:829-895",
        ["01", "05"],
    ),
    (
        "v2",
        "v",
        "bug",
        "V2 · “Add policy” makes routing local-only",
        "A matching policy without allow_cloud sets local_only, which drops LAN peers too, not just cloud. Both UIs' default draft matches all OpenAI-format traffic.\nrouting_policy.py:130-138 · pool.py:878",
        ["01"],
    ),
    (
        "v3",
        "v",
        "bug",
        "V3 · Cluster token can't be removed",
        "An empty value means “keep”; the macOS “Require token” off switch is a silent no-op.\nconfig_merge.py:416-422",
        ["01", "04"],
    ),
    (
        "v4",
        "v",
        "bug",
        "V4 · Adopted gateway strategy persisted (F-149)",
        "A peer copies the gateway strategy at runtime; the next dashboard Save writes it to disk, contrary to “never persisted”.\nservice/core.py:200-208",
        ["01", "04", "06"],
    ),
    (
        "v5",
        "v",
        "bug",
        "V5 · Specific LAN IP bind not seen as LAN",
        "is_lan_listen only knows wildcard binds, so LAN guards, doctor checks and LAN defaults are skipped.\nmodels.py:864-872",
        ["01"],
    ),
    (
        "v6",
        "v",
        "evidence",
        "V6 · Five cloud switches, one dead",
        "cloud.enabled, fallback, fallback_enabled, cloud_priority (read nowhere) and routing.allow_remote overlap; the Cloud page misstates the default.\nmodels.py:617",
        ["01", "05"],
    ),
    (
        "v7",
        "v",
        "evidence",
        "V7 · Metrics are rich but forgotten",
        "Longest window 24 h, in memory only; failures never reach the ledger; served model not recorded; config fingerprint is thin and overwritten.\ntelemetry.py:172 · accounting.py:388-419",
        ["03", "06"],
    ),
    (
        "v8",
        "v",
        "evidence",
        "V8 · Heartbeats carry config; receiver drops it",
        "Pools, aliases, cloud policy and token state are already on the wire; only strategy/scoring/capacity/version are compared.\nstatus.py:161-254 · swarm_tasks.py:97-131",
        ["04"],
    ),
    (
        "e1",
        "v",
        "evidence",
        "Config history: 55 versions, hand-backed-up",
        "31 changes in the last 13 days. Aliases changed in 25 of 54 versions, pool models in 21, backend rows in 19. Thresholds went in circles (spillover cap 12→2→8→32→8).",
        ["02"],
    ),
    (
        "e2",
        "v",
        "evidence",
        "Most of the config points at nothing",
        "Only 9 of 45 model names in aliases and pools are served by an online node; 5 of 9 enabled backends refuse connections; doctor still reports OK.",
        ["02"],
    ),
    (
        "e3",
        "v",
        "evidence",
        "16 of 16 contradictory configs accepted",
        'Guards are four write-path checks, not a semantic validator; extra="allow" lets key typos load silently. 27 silent conflicts catalogued.',
        ["01"],
    ),
    # --- themes
    (
        "t1",
        "t",
        "theme",
        "Writers conflict before users do",
        "Six code paths write config.toml from two bases (in-memory vs disk) with no revision check. Fix the writer before redesigning pages.",
        ["01", "05"],
    ),
    (
        "t2",
        "t",
        "theme",
        "Guards check writes, not meaning",
        "No lint for inert settings, contradictory pairs, or references to models/hosts nobody serves.",
        ["01", "02", "06"],
    ),
    (
        "t3",
        "t",
        "theme",
        "User hand-tunes what the router could measure",
        "Aliases used as fallback chains; pool membership edited after failures; thresholds tuned by hand. The numbers exist but are discarded.",
        ["02", "03"],
    ),
    (
        "t4",
        "t",
        "theme",
        "“What answers model X?” spans six pages",
        "Endpoints, pools, aliases, policies, source rewrites and cloud fallback, with no resolver preview (“Try this rule” is permanently disabled).",
        ["05", "01"],
    ),
    (
        "t5",
        "t",
        "theme",
        "Swarm intent is global, settings are per node",
        "Nothing synced except a runtime strategy copy; “secure” means four things; token mismatch fails silently.",
        ["04"],
    ),
    (
        "t6",
        "t",
        "theme",
        "One decision split into many knobs",
        "Cloud = 5 switches; concurrency = 5 caps on 4 pages; mesh role = 3 booleans.",
        ["01"],
    ),
    # --- paths
    (
        "p1",
        "p",
        "path",
        "Path 1 · Make it safe (M)",
        "One writer + revision check (409 on stale) · in-product config history & rollback · semantic + dead-reference lint in apply_config_guards and doctor · pending-changes drawer · swarm drift panel from heartbeat data.",
        ["01", "04", "05"],
    ),
    (
        "p2",
        "p",
        "path",
        "Path 2 · Let data decide (M→L)",
        "Phase 0 metric fixes → SQLite rollups keyed by model × engine × node × config fingerprint (lifetime/7d/24h) → /leaderboard API, CLI, dashboard (several boards, not one score) → gateway-merged mesh view + light probes → recommendations as config diffs; opt-in error-rate penalty only.",
        ["03"],
    ),
    (
        "p3",
        "p",
        "path",
        "Path 3 · Consolidate concepts (L)",
        "Intent-level controls via migrations: cloud mode enum, policy locality=inherit, mesh role, exposure (local / open LAN / secured), one Capacity panel, one Endpoints list · Models workspace with per-node resolution + stats · swarm modes + one invite + overlapping token rotation.",
        ["01", "04", "05"],
    ),
    (
        "p4",
        "p",
        "hold",
        "Path 4 · Gateway-owned desired state (L) — hold",
        "Most powerful, but on an open LAN the unauthenticated heartbeat becomes a remote-config channel. Revisit only if drift data shows real divergence; ship “Copy from gateway” first.",
        ["04"],
    ),
    (
        "px",
        "p",
        "hold",
        "Not recommended: refuse conflicting peers",
        "Reverses the written “advisory, nothing refuses a peer” decision (update.py:182). ~30 other rejected/deferred ideas are listed in report 06 §3.",
        ["06"],
    ),
    # --- sequence
    (
        "s0",
        "s",
        "phase",
        "Phase 0 · Bug fixes (S each)",
        "V1 writer clobber · V2 policy default · V3 token removal · V4 / F-149 · agent_id cloned by export|import · metrics Phase 0 (failures, served model, task class, fingerprint, unique bench prompt).",
        [],
    ),
    (
        "s1",
        "s",
        "phase",
        "Phase 1 · Path 1",
        "Makes every later change safe, previewable and reversible.",
        [],
    ),
    (
        "s2",
        "s",
        "phase",
        "Phase 2 · Path 2",
        "Read-only leaderboard first, then recommendations through the Phase 1 drawer.",
        [],
    ),
    (
        "s3",
        "s",
        "phase",
        "Phase 3 · Path 3",
        "Needs Phase 1 preview/rollback and Phase 2 stats on the Models page to be worth it.",
        [],
    ),
    (
        "s4",
        "s",
        "hold",
        "Later",
        "Path 4 if drift data justifies it; Simple/Expert mode once recommendations exist.",
        [],
    ),
    # --- decisions
    (
        "d1",
        "d",
        "decision",
        "Single settings surface?",
        "/ui/ as the one surface with macOS embedding it (F-146), or two hand-written UIs at parity (PROGRAM.md §6.6)? Sets the cost of Path 3.",
        ["06"],
    ),
    (
        "d2",
        "d",
        "decision",
        "What does “best model” mean?",
        "Fastest, most reliable, tool use, per task class? Recommended: several leaderboards, not one score.",
        ["03"],
    ),
    (
        "d3",
        "d",
        "decision",
        "Recommend or auto-apply?",
        "Recommended: recommend only, plus an opt-in error-rate penalty.",
        ["03"],
    ),
    (
        "d4",
        "d",
        "decision",
        "Flip routing.scoring to eta?",
        "Past its promised date; the macOS scoring picker is the gate.",
        ["06"],
    ),
    (
        "d5",
        "d",
        "decision",
        "Metrics budget",
        "Retention period and how much idle GPU time probes may use.",
        ["03"],
    ),
]

E = [
    ("q1", "v1"),
    ("q1", "v2"),
    ("q1", "v3"),
    ("q1", "v5"),
    ("q1", "e3"),
    ("q1", "e2"),
    ("q2", "v7"),
    ("q2", "e1"),
    ("q3", "v8"),
    ("q3", "v3"),
    ("q3", "v4"),
    ("q4", "t4"),
    ("q4", "t6"),
    ("v1", "t1"),
    ("v4", "t1"),
    ("v2", "t2"),
    ("v5", "t2"),
    ("e2", "t2"),
    ("e3", "t2"),
    ("v6", "t6"),
    ("e1", "t3"),
    ("v7", "t3"),
    ("v8", "t5"),
    ("v3", "t5"),
    ("t1", "p1"),
    ("t2", "p1"),
    ("t3", "p2"),
    ("t4", "p3"),
    ("t5", "p1"),
    ("t5", "p3"),
    ("t5", "p4"),
    ("t6", "p3"),
    ("p1", "s1"),
    ("p2", "s2"),
    ("p3", "s3"),
    ("p4", "s4"),
    ("v1", "s0"),
    ("v2", "s0"),
    ("v3", "s0"),
    ("v4", "s0"),
    ("s0", "s1"),
    ("s1", "s2"),
    ("s2", "s3"),
    ("s3", "s4"),
    ("d1", "p3"),
    ("d2", "p2"),
    ("d3", "p2"),
    ("d4", "p2"),
    ("d5", "p2"),
]

REPORTS = {
    "00": "00-synthesis.md",
    "01": "01-config-interaction-matrix.md",
    "02": "02-live-evidence-config-history.md",
    "03": "03-metrics-and-model-leaderboard.md",
    "04": "04-swarm-settings.md",
    "05": "05-ui-information-architecture.md",
    "06": "06-prior-plans-reconciliation.md",
}


def build_canvas() -> dict:
    col_w, gap_x, card_w = 360, 140, 360
    nodes, edges = [], []
    y_by_col: dict[str, int] = {c: 140 for c, _ in COLUMNS}
    for i, (cid, label) in enumerate(COLUMNS):
        x = i * (col_w + gap_x)
        nodes.append(
            {
                "id": f"col-{cid}",
                "type": "text",
                "text": f"# {label}",
                "x": x,
                "y": 0,
                "width": card_w,
                "height": 100,
            }
        )
    for nid, col, kind, title, body, refs in N:
        i = [c for c, _ in COLUMNS].index(col)
        x = i * (col_w + gap_x)
        lines = body.count("\n") + 1 + len(body) // 48
        h = 110 + lines * 24
        ref_txt = ""
        if refs:
            ref_txt = "\n\n" + " · ".join(f"[[{REPORTS[r]}|{r}]]" for r in refs)
        nodes.append(
            {
                "id": nid,
                "type": "text",
                "text": f"## {title}\n\n{body}{ref_txt}",
                "x": x,
                "y": y_by_col[col],
                "width": card_w,
                "height": h,
                "color": KINDS[kind][0],
            }
        )
        y_by_col[col] += h + 40
    max_y = max(y_by_col.values())
    for j, (key, fname) in enumerate(REPORTS.items()):
        nodes.append(
            {
                "id": f"file-{key}",
                "type": "file",
                "file": f"{REPO_REL}/{fname}",
                "x": j * 420,
                "y": max_y + 160,
                "width": 380,
                "height": 400,
            }
        )
    nodes.append(
        {
            "id": "grp-reports",
            "type": "group",
            "label": "Evidence reports",
            "x": -40,
            "y": max_y + 100,
            "width": len(REPORTS) * 420 + 40,
            "height": 500,
        }
    )
    for k, (a, b) in enumerate(E):
        edges.append(
            {
                "id": f"e{k}",
                "fromNode": a,
                "toNode": b,
                "fromSide": "right",
                "toSide": "left",
            }
        )
    return {"nodes": nodes, "edges": edges}


HTML_TMPL = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Config simplification review · netllm · 2026-12-22</title>
<style>
:root{color-scheme:light dark;--bg:#f6f6f4;--card:#fff;--ink:#1c1c1e;--mut:#6b6b70;--line:#d4d4d8;--hi:#1c1c1e}
@media (prefers-color-scheme:dark){:root{--bg:#141416;--card:#1f1f23;--ink:#ececef;--mut:#9a9aa2;--line:#3a3a40;--hi:#ececef}}
*{box-sizing:border-box}html,body{margin:0;height:100%;background:var(--bg);color:var(--ink);font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif;overflow:hidden}
header{position:fixed;inset:0 0 auto 0;z-index:5;display:flex;gap:16px;align-items:center;padding:10px 16px;background:color-mix(in srgb,var(--bg) 88%,transparent);backdrop-filter:blur(8px);border-bottom:1px solid var(--line)}
header h1{font-size:15px;margin:0;font-weight:600}header .sub{color:var(--mut);font-size:12px}
header .sp{flex:1}header button,header a{font:inherit;font-size:12px;color:var(--ink);background:var(--card);border:1px solid var(--line);border-radius:6px;padding:4px 10px;cursor:pointer;text-decoration:none}
.legend{display:flex;gap:10px;white-space:nowrap;font-size:12px;color:var(--mut)}.legend i{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:4px;vertical-align:-1px}
#vp{position:absolute;inset:0;cursor:grab}#vp.drag{cursor:grabbing}
#world{position:absolute;left:0;top:0;transform-origin:0 0}
svg{position:absolute;left:0;top:0;overflow:visible;pointer-events:none}
path.edge{fill:none;stroke:var(--line);stroke-width:1.5;transition:stroke .15s,opacity .15s}
path.edge.on{stroke:var(--hi);stroke-width:2.2}.dim path.edge:not(.on){opacity:.15}
.colh{position:absolute;width:300px;white-space:nowrap;font-size:12px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:var(--mut)}
.card{position:absolute;width:300px;background:var(--card);border:1px solid var(--line);border-left:5px solid var(--k);border-radius:10px;padding:10px 12px 10px 12px;box-shadow:0 1px 2px #0000000d;cursor:pointer;transition:opacity .15s,box-shadow .15s}
.card h3{margin:0 0 6px;font-size:13.5px;line-height:1.3}.card p{margin:0;font-size:12.5px;color:var(--mut);white-space:pre-line}
.card .refs{margin-top:8px;display:flex;gap:6px;flex-wrap:wrap}.card .refs a{font-size:11px;padding:1px 7px;border-radius:99px;border:1px solid var(--line);color:var(--ink);text-decoration:none}
.card .refs a:hover{border-color:var(--k)}
.dim .card:not(.on){opacity:.28}.card.on{box-shadow:0 0 0 2px var(--k)}
footer{position:fixed;right:12px;bottom:10px;font-size:11px;color:var(--mut)}
</style>
</head>
<body>
<header>
  <div><h1>Config simplification review</h1><div class="sub">netllm · 6 investigators · 2026-12-22 · drag to pan · scroll to zoom · click a card to trace its links</div></div>
  <div class="legend">__LEGEND__</div>
  <span class="sp"></span>
  <a href="00-synthesis.md">Synthesis</a>
  <button id="fit">Fit</button>
</header>
<div id="vp"><div id="world"><svg id="edges"></svg></div></div>
<footer>Generated by build_board.py — edit the data there, not this file.</footer>
<script>
const COLS = __COLS__, NODES = __NODES__, EDGES = __EDGES__, REPORTS = __REPORTS__, KINDS = __KINDS__;
const world = document.getElementById('world'), svg = document.getElementById('edges'), vp = document.getElementById('vp');
const COLW = 300, GAPX = 120, TOP = 40, GAPY = 22;
const el = {}, colY = {};
COLS.forEach(([c, label], i) => {
  const h = document.createElement('div'); h.className = 'colh'; h.textContent = label;
  h.style.left = (i * (COLW + GAPX)) + 'px'; h.style.top = '0px'; world.appendChild(h); colY[c] = TOP;
});
for (const n of NODES) {
  const d = document.createElement('div'); d.className = 'card'; d.style.setProperty('--k', KINDS[n.kind][1]);
  const i = COLS.findIndex(c => c[0] === n.col);
  d.innerHTML = '<h3></h3><p></p><div class="refs"></div>';
  d.querySelector('h3').textContent = n.title; d.querySelector('p').textContent = n.body;
  const refs = d.querySelector('.refs');
  for (const r of n.refs) { const a = document.createElement('a'); a.href = REPORTS[r]; a.textContent = 'report ' + r; a.title = REPORTS[r]; a.onclick = e => e.stopPropagation(); refs.appendChild(a); }
  if (!n.refs.length) refs.remove();
  world.appendChild(d); d.style.left = (i * (COLW + GAPX)) + 'px'; d.style.top = colY[n.col] + 'px';
  colY[n.col] += d.offsetHeight + GAPY; el[n.id] = d; d.dataset.id = n.id;
}
const paths = [];
function draw() {
  svg.innerHTML = '';
  for (const [a, b] of EDGES) {
    const A = el[a], B = el[b];
    let x1 = A.offsetLeft + A.offsetWidth, y1 = A.offsetTop + A.offsetHeight / 2;
    let x2 = B.offsetLeft, y2 = B.offsetTop + B.offsetHeight / 2;
    if (x2 < x1) { x1 = A.offsetLeft; x2 = B.offsetLeft + B.offsetWidth; }
    if (A.offsetLeft === B.offsetLeft) { x1 = A.offsetLeft + A.offsetWidth; x2 = x1; }
    const dx = Math.max(40, Math.abs(x2 - x1) / 2);
    const s1 = x2 >= x1 ? 1 : -1;
    const p = document.createElementNS('http://www.w3.org/2000/svg', 'path');
    const c1 = x1 + dx * s1, c2 = (A.offsetLeft === B.offsetLeft) ? x2 + dx : x2 - dx * s1;
    p.setAttribute('d', `M${x1},${y1} C${c1},${y1} ${c2},${y2} ${x2},${y2}`);
    p.setAttribute('class', 'edge'); p.dataset.a = a; p.dataset.b = b; svg.appendChild(p);
  }
}
draw();
let sel = null;
function select(id) {
  sel = sel === id ? null : id;
  document.body.classList.toggle('dim', !!sel);
  Object.values(el).forEach(c => c.classList.remove('on'));
  svg.querySelectorAll('path').forEach(p => p.classList.remove('on'));
  if (!sel) return;
  const seen = new Set([sel]);
  // trace both directions transitively
  const walk = (id, dir) => { for (const [a, b] of EDGES) { const [f, t] = dir ? [a, b] : [b, a];
    if (f === id) { svg.querySelectorAll(`path[data-a="${a}"][data-b="${b}"]`).forEach(p => p.classList.add('on'));
      if (!seen.has(t)) { seen.add(t); walk(t, dir); } } } };
  walk(sel, true); walk(sel, false);
  seen.forEach(id => el[id].classList.add('on'));
}
Object.values(el).forEach(c => c.addEventListener('click', e => { e.stopPropagation(); select(c.dataset.id); }));
let s = 1, tx = 24, ty = 80, drag = null;
const apply = () => world.style.transform = `translate(${tx}px,${ty}px) scale(${s})`;
function fit() {
  const w = COLS.length * (COLW + GAPX), h = Math.max(...Object.values(colY));
  s = Math.min((innerWidth - 48) / w, (innerHeight - 110) / h, 1); tx = 24; ty = 80; apply();
}
fit(); document.getElementById('fit').onclick = fit;
vp.addEventListener('pointerdown', e => { if (e.target.closest('.card')) return; drag = [e.clientX - tx, e.clientY - ty, e.clientX, e.clientY]; vp.classList.add('drag'); vp.setPointerCapture(e.pointerId); });
vp.addEventListener('pointermove', e => { if (!drag) return; tx = e.clientX - drag[0]; ty = e.clientY - drag[1]; apply(); });
vp.addEventListener('pointerup', e => { if (drag && Math.hypot(e.clientX - drag[2], e.clientY - drag[3]) < 4 && sel) select(sel); drag = null; vp.classList.remove('drag'); });
vp.addEventListener('wheel', e => { e.preventDefault(); const k = Math.exp(-e.deltaY * 0.0015), ns = Math.min(2, Math.max(0.2, s * k));
  tx = e.clientX - (e.clientX - tx) * ns / s; ty = e.clientY - (e.clientY - ty) * ns / s; s = ns; apply(); }, { passive: false });
</script>
</body>
</html>
"""


def build_html() -> str:
    nodes = [
        {"id": i, "col": c, "kind": k, "title": t, "body": b, "refs": r}
        for i, c, k, t, b, r in N
    ]
    legend_items = [
        ("question", "Question"),
        ("bug", "Verified bug"),
        ("evidence", "Evidence"),
        ("theme", "Theme"),
        ("path", "Path / phase"),
        ("hold", "Hold / later"),
    ]
    legend = "".join(
        f'<span><i style="background:{KINDS[k][1]}"></i>{html.escape(label)}</span>'
        for k, label in legend_items
    )
    out = HTML_TMPL
    for key, val in {
        "__LEGEND__": legend,
        "__COLS__": json.dumps(COLUMNS),
        "__NODES__": json.dumps(nodes, ensure_ascii=False),
        "__EDGES__": json.dumps(E),
        "__REPORTS__": json.dumps(REPORTS),
        "__KINDS__": json.dumps(KINDS),
    }.items():
        out = out.replace(key, val)
    return out


def main() -> None:
    ids = {n[0] for n in N}
    bad = [(a, b) for a, b in E if a not in ids or b not in ids]
    if bad:
        raise SystemExit(f"edges reference unknown nodes: {bad}")
    (HERE / "review.canvas").write_text(
        json.dumps(build_canvas(), indent=1, ensure_ascii=False) + "\n"
    )
    (HERE / "review-board.html").write_text(build_html())
    print("wrote review.canvas and review-board.html")


if __name__ == "__main__":
    main()
