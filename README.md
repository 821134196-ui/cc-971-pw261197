# topopath — protected path planning over a virtual topology

A small, dependency-free planner for primary/standby (active/standby) routes
where **"the paths don't cross"** is not the same as **"one failure won't kill
both."** A pair of virtual links can look disjoint in the router graph and
still ride the same physical cable; this tool makes that distinction explicit,
plans accordingly, and — when no plan exists — says exactly which constraint
group is responsible.

```
routers ── virtual links ── physical cables (spans)
   L_BC ─┐
         ├── C_SHARED (SPAN_SHARED)      ← two "different" links, one cut
   L_DE ─┘
```

## The two protection levels

| mode      | routes may not share …                                  | typical use                         |
|-----------|----------------------------------------------------------|-------------------------------------|
| `network` | a transit **router** or a **virtual link**               | router/interface-diverse protection |
| `risks`   | …plus a transit router, a **physical cable**, or a **span** | survive a physical cut            |

Every plan reports **both** booleans, so a `network` plan that happens to share
a cable is flagged with a warning rather than silently accepted as "diverse."
When `risks` fails, the diagnosis offers the cheaper `network` pair it rejected
— the downgrade is visible, including the exact cables/spans it would share.

## The trade-off, made concrete

`fixtures/shared_cable_detour.json` is built so that the cheapest router-disjoint
pair is *not* failure-disjoint, and true failure-disjointness requires a detour:

```
              B ───────── C
            /  ╲        /  ╲
          A      ╲     /     Z          L_BC and L_DE share cable C_SHARED
            ╲      ╲  /     /
              D ─── E      /           cheap pair  A-B-C-Z / A-D-E-Z  = 9
                ╲         /
                  F ─ G ─ E            detour      A-F-G-E-Z           = +10
                ╲
                  H ─ J ─ Z            second detour (even longer)
```

```
$ PYTHONPATH=src python3 -m topopath scenario fixtures/shared_cable_detour.json -s A -d Z -b 4
[network]  total cost 9
  primary   A -> B -> C -> Z
  secondary A -> D -> E -> Z
  router-disjoint yes   physical-disjoint NO 
  shared: cables=['C_SHARED'] spans=['SPAN_SHARED']

[risks]  total cost 19
  primary   A -> B -> C -> Z
  secondary A -> F -> G -> E -> Z
  router-disjoint yes   physical-disjoint yes

trade-off: requesting physical-failure disjointness costs +10 (9 -> 19) …
```

`fixtures/cable_island.json` is the harder case: only two routes exist and they
share `C_SHARED`. `network` succeeds; `risks` fails with a `risk-disjoint`
diagnosis naming the shared cable and the network-only pair you could accept
instead.

## Re-planning after maintenance

`Planner.replan(request_id, restrictions=[...])` re-routes one demand while:

* **preserving every other request's reservations** (the commit only releases
  and re-books the re-planned request's own capacity);
* making the request's **own held capacity reusable** during the search, so a
  previous booking never blocks its own re-route;
* being **atomic** — a failed re-plan leaves both the old plan and the
  reservation book exactly as they were (`details["state_unchanged"] == True`).

`replan_all([...])` does this for several requests in order, recording each
outcome in a `BatchReport` and continuing past per-request failures.

Restrictions (`exclude-router` / `exclude-link` / `exclude-cable`) must name
real resources; an unknown target raises instead of silently degrading
protection. Pass `restrictions=[]` once the repair window closes.

## When a request fails

Every failure is a `RoutingFailure` with a stable `kind` and a JSON diagnosis.
The diagnosis always names the **blocking constraint group**:

| kind                     | meaning                                                           |
|--------------------------|-------------------------------------------------------------------|
| `endpoint-unreachable`   | disconnected even with other constraints relaxed                  |
| `network-disjoint`       | no router/link-disjoint pair exists                               |
| `risk-disjoint`          | pairs are router-disjoint but share a cable/span                  |
| `capacity`               | a diverse path/pair exists but cannot carry the bandwidth         |
| `protection`             | only one usable path exists                                       |
| `maintenance-restrictions` | exclusions removed the backup route                             |
| `joint-constraints`      | two groups are each satisfiable alone, never together             |

To classify, the planner re-runs the search with capacity ignored and again
with maintenance restrictions ignored, then reports which probe unlocks a plan.
It also lists the closest rejected pairs and the resources they share, the
capacity shortfalls with the requests holding the capacity, and the specific
maintenance exclusions that bind.

```
$ PYTHONPATH=src python3 -m topopath plan fixtures/cable_island.json -s A -d Z -b 4 -m risks
ROUTING FAILED [risk-disjoint]
  …
  blocking constraint group: physical failure-risk disjointness (cables / spans)
  closest candidate pairs and what they share:
    ['L_AB','L_BC','L_CZ'] vs ['L_AD','L_DE','L_EZ'] -> cable=['C_SHARED'], span=['SPAN_SHARED']
  if you accept weaker (network-only) protection: … total cost 9, but shares cables=['C_SHARED'] …
  state: unchanged (no reservations were modified)
```

A routing failure exits with status `2`; the `--json` flag prints the full
diagnosis for tooling.

## Install / run

Pure standard library, Python ≥ 3.10. No install step needed for the CLI:

```bash
PYTHONPATH=src python3 -m topopath --help
PYTHONPATH=src python3 -m topopath show   fixtures/shared_cable_detour.json
PYTHONPATH=src python3 -m topopath plan   fixtures/shared_cable_detour.json -s A -d Z -b 4 -m risks --json
PYTHONPATH=src python3 -m topopath replan fixtures/shared_cable_detour.json -s A -d Z -b 4 -m risks \
        --exclude-cable C_AF --reason "conduit work"
PYTHONPATH=src python3 examples/demo.py
```

Optional editable install (adds a `topopath` console script, and pytest config):

```bash
pip install -e .
```

## Tests

```bash
python3 -m unittest discover -s tests -p 'test_*.py'   # or: pytest
```

42 tests cover topology/resource modelling, overlap maths (including the
router-disjoint-but-cable-sharing pair), both protection modes, every failure
classification, reservation preservation and atomicity on failed re-plans, batch
re-planning, and the CLI's exit codes and JSON shape.

## Layout

```
src/topopath/
  model.py      Topology, Link, Cable, Request, Restriction, JSON I/O
  resources.py  reservation book, path resource footprint, overlap maths
  engine.py     Planner: YEN K-shortest + exhaustive disjoint-pair selection,
                transactional commit, structured failure diagnosis
  errors.py     FailureKind + RoutingFailure
  cli.py        plan / replan / show / scenario commands
fixtures/       shared_cable_detour (trade-off), cable_island (risk impossible)
examples/demo.py  end-to-end walkthrough
tests/          unittest suite
```

## Design choices worth knowing

* **Enumeration, not one-shot heuristics.** For each request the planner
  enumerates the K cheapest capacity-feasible loopless paths (Yen), then checks
  every pair for disjointness. Small networks make this cheap and make the
  cost/shared-cable trade-off explicit. `k` is configurable per call.
* **Symmetric guarantees.** The same pairwise check produces both the
  router-level and physical-level verdicts, so the reported booleans can never
  disagree with the chosen paths.
* **Synthetic risk units.** A link with no cable annotation is treated as its
  own risk unit (`link:<id>`), so failure-disjointness is never vacuously true
  on an unannotated topology.
* **Reservations are directional.** A duplex cable carries both directions;
  capacity is booked on the specific directed links each route traverses.
* **Atomicity over convenience.** Nothing is written to the reservation book
  until a complete protected pair has been found and vetted.
