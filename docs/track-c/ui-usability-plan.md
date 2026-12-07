# UI usability and readability plan (Track C)

Goal: someone new to WaveRoot answers three questions in under a minute,
without scrolling past the first screen: what failed and when; which line most
likely caused it; what evidence supports that.

Constraints (from `docs/track-c/playbook.md`): times stay `BigInt`, bits stay
strings and x/z are never numbers; waveform tracks stay a few memoized paths;
panels scroll internally; honesty labels (real vs synthetic, "not validated",
"ranks are ordinal") stay; fixtures are regenerated, never hand-edited.

Baseline (real FIFO report, 1440x900, `main` at c0d3dd9): page 4,959 px tall;
waveform starts 4,385 px down; 10 suspect cards at 45-64 words each, each with
"Confidence: not supplied"; graph draws 51 nodes at 32% zoom (12 px labels
render at about 4 px); long source lines run off the source panel.

## Phase 1: wording and noise (done)
- Removed "Confidence: not supplied" (the contract has no confidence field).
- Suspect cards lead with the verified source line (only when the file's
  SHA-256 matches the report); the reason is two lines until the card is
  selected (full text stays in the DOM).
- Plain labels: "Sampled: after the clock edge settles", "Time (exact)".
- Source lines wrap instead of running off the panel.
- Default radix "Auto": single bits binary, buses hex, exact bits always shown.
- Hosted page: one welcome block; one line once a report is open.
- Result on the same report: page 4,273 px (-14%), suspect list -24%, cards
  -31% each, no sideways overflow in the source panel.

## Phase 2: one-screen layout (done)
- Wide layout: suspects next to the source, the waveform directly below, then
  the graph, then assertion candidates collapsed in a `<details>`. The suspect
  list and source box scroll inside fixed heights.
- Top 3 suspects, plus the selected one, with "Show N more".
- Failure card: "also mismatched" and per-mode counts on one line.
- With a report open, an offline analysis service is one line (full reason
  kept as the tooltip).
- Measured on the real FIFO report (same script before and after):

  | Viewport | Failure | Suspect #1 | Source line | Waveform panel | First track |
  | --- | --- | --- | --- | --- | --- |
  | 1920x1080 | yes | yes | yes | yes | yes |
  | 1536x864 | yes | yes | yes | header | no (952 px) |
  | 1440x900 | yes | yes | yes | header | no (968 px) |
  | 1280x800 | yes | yes | yes | no | no |

  Before: the waveform started at 3,702 px at 1440x900; page 4,273 -> 1,986 px.
- CI: `ui/scripts/visual_check.py` now fails unless everything is on the first
  screen at 1920x1080, and everything but the first track at 1440x900. Its
  overlap check now measures only the visible part of each element (clipped by
  scrolling containers); an injected real overlap still fails at every width.
- Not done: the remaining ~70 px at 1440x900, and a header that fits one row
  (the long run title wraps the actions to a second row).

## Phase 3: a readable graph (done)
- Default "Causal path" view: the retained path from the selected node (or
  suspect #1 when the failure itself is selected) to the failure, plus that
  node's direct inputs; pruned edges are never followed. "Full graph" draws
  everything; the keyboard node list always lists every node.
- Minimum zoom 11/12, and node detail text raised from 10 to 12 px, so no
  label renders below 11 px in either view.
- Long paths are capped at 25 nodes nearest the selected node (plus the
  failure), with the number left out stated; the full graph and the list keep
  the rest. Re-fitting uses React Flow's fitView, without remounting.
- Real FIFO report: 5 of 51 nodes drawn, all inside the pane, labels 15 px
  (before: 51 nodes at 32% zoom, about 4 px). Full graph: labels 11 px; it pans
  rather than shrinking (12-15 of 51 nodes in view).
- Cost, measured: suspect selection on the 1,000-node benchmark is about 31 ms
  median (worst sample 77-91 ms) instead of about 16 ms, because that report's
  graph is now drawn at all (the old view refused it). The 100 ms target holds.
- CI (`visual_check.py`): the path view must fit its pane and no label may be
  below 11 px in either view. The layout check walks back along the path
  (clicking an input re-focuses the view) before clicking the earlier node.

## Phase 4: first-time guidance (done)
- A compact "How to read this" strip (first failure, ranked suspects as
  evidence not proof, the evidence panels; what mutant and correct mean) with
  the first report; "Got it" hides it for good (browser storage; if storage is
  blocked it stays hidden for the session and nothing breaks).
- Sample names say what each bug is (e.g. "FIFO mutant, real Verilator run:
  the wrap bit is not toggled"); the run panel's variants read "mutant
  (injected bug)" and "correct (original design)".
- Hosted site: a collapsible "Run it yourself, in three steps" box with
  copyable commands.
- Cost: the strip takes two lines. First visit at 1440x900: failure, suspect
  #1 and the source line stay on the first screen, the waveform panel does
  not; after "Got it" the phase 2 layout is back. CI checks both visits.

## Phase 5: accessibility and polish (accessibility done)
- An axe-core (4.10.2, dev dependency only) WCAG 2.1 A/AA audit found three
  real problems, all fixed: React Flow's attribution link at 2.78:1 contrast;
  the phone layout's selected tab, white on cyan at 1.7:1; and two scrolling
  regions (source code, waveform tracks) that keyboard users could not focus.
- Zero violations now on the start page, the FIFO report (default and with
  everything expanded), the ALU, pass, timeout and inconclusive reports, all
  four phone tabs, and the hosted build.
- CI: `visual_check.py` runs that audit on 11 states and fails on any
  violation (checked by reintroducing the tab contrast bug: it fails).
- Done after phase 5: thousands separators in every exact time ("55,000
  ps"), grouped on the bigint's own digits (never a float or the browser
  locale), and an optional light theme. The header's "Light theme" toggle
  (`aria-pressed`) sets `data-theme` on `<html>`; every colour, including the
  waveform canvas and graph edges, is a CSS token with dark and light values.
  Dark stays the default; the choice is remembered per browser
  (`waveroot.theme`, wrapped in try/catch). The axe gate now also covers nine
  light-theme states (20 in all, zero violations).

## How we know it is better
CI layout assertions (one-screen target, minimum graph label size, no clipped
source), axe-core contrast checks, the existing tests, and a small usability
test (3-5 people, at least one outside the team; three timed tasks on the
hosted FIFO example, before and after). Nobody has been observed using the UI
yet; the problems above come from screenshots and measurements.
