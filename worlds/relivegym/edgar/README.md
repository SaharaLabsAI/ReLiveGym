# edgar (world)

A read-only mirror of data.sec.gov's JSON endpoints at `https://edgar.example`, served as of the request's virtual
time: the paper's `sec` host (the paper's tasks/edgar_portfolio/web/sec_app.py and edgar.py),
ported. Used by `relivegym/filing-tracking` (web filing tracking).

| file | what |
|---|---|
| `env.yaml` | the contract: hosts `edgar.example`, `modes.sim: replay`, writes refused, the data entry, its span |
| `edgar_env.py` | the environment: routes, the as-of cut, the request log `<state>/<agent>/requests.jsonl` |
| `edgar_store.py` | the snapshot cut as of an instant and the paper's gold rules (also read by the recipe's truth) |
| `build/recipe.py` | the recipe: the snapshot from the SEC's public endpoints, and the filing-tracking truth from it |
| `artifacts/relivegym-edgar-snapshot-20260916-v1.rgym-artifact.json` | its manifest (73 files, 179,352,746 bytes) |

What the store holds: `company_tickers.json` and, for 35 CIKs (the 33 holdings of the paper's cell, DIS and CAT),
`submissions/` and `companyfacts/` as fetched on 2026-09-16; `fetch_manifest.json` and `meta.json`. Nothing is
derived and nothing scorer-side is added: the gold of a filing is the same files, read by the grader's truth build.

Build from the source (71 requests to www.sec.gov and data.sec.gov, about two minutes). The SEC asks every
automated client for a name and a contact address, so the recipe takes yours from `SEC_USER_AGENT` and refuses to
start without it:

```sh
SEC_USER_AGENT="<your name> <your address>" rgym data build relivegym-edgar-snapshot-20260916-v1
```

It builds the snapshot and `relivegym-edgar-truth-v1` together. A snapshot taken today holds later filings than the
registered one, so it is a local build with its own digest; inside the task's window (2026-04-01 to 06-01) the
filings are the same, apart from the SEC's own corrections of acceptance times.
