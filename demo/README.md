# The in-browser demo

A page anyone with the link can use, with no server: the engine itself runs in the visitor's
browser under [Pyodide](https://pyodide.org) (Python compiled to WebAssembly). A visitor can

* explore the synthetic county (Harlow County, fictional) as leadership or as the consultant;
* switch between the low, base and high values of every assumption;
* open any cell of the cost matrix, then any action in it, down to each line item's formula;
* see the units whose discipline rate stands out or is rising (Phase 2);
* price an intervention for a unit, from a library figure or their own (Phase 3);
* put in their own value for any assumption and watch every page recompute;
* load their own HR export as CSV files, map its columns and codes onto the template, check
  it with a dry run, and cost it.

Nothing is sent anywhere and nothing is saved: a reload starts again.

## Build

```bash
make browser-demo          # writes build/demo/
```

`demo/build.py` downloads Pyodide from its npm release and checks it against npm's published
integrity hash, and downloads the engine's libraries at the versions in `requirements.lock`,
each checked against the fingerprint the lock file holds; anything that does not match stops
the build. It then bundles `src/wri_engine`, `config/`, the synthetic county at the usual
seed and `demo/bridge.py`.

The archives are written as base64 text (`*.b64.txt`) because the artifact host serves text
and scripts but not archives; the page decodes them. `python demo/build.py --raw` also keeps
the plain files. The folder can be served by any static web server, for example
`python -m http.server -d build/demo`.

## How it fits the rules

* **`demo/bridge.py` stands in for the API.** It calls the same functions the API's handlers
  call (the same `EngineState`, role capabilities, small-group rules, detection, appraisal and
  intake mapping), and `tests/test_demo_bridge.py` holds each of its views to what the API
  returns for the same request, so the two cannot drift apart unnoticed.
* **CLAUDE.md rule 3 (the UI never imports the engine) is kept by the product's own screen.**
  The demo is a separate, deliberate exception: there is no server for a page to call, so the
  engine runs beside the page. The page itself only calls the bridge by view name with JSON.
* **The roles here illustrate, they do not protect.** Everything runs on the visitor's own
  computer, so a visitor can read whatever the bridge holds. That is acceptable only because
  what it holds is the synthetic county or the visitor's own files. The licensed product's
  role gating is enforced on the server, before data leaves it (rule 10), and does not rest
  on this page.
* **What it leaves out:** sign-in, licensing, engagements, the audit log, kept appraisals and
  findings, and the PDF and workbook.
