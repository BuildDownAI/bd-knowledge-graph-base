# bd-knowledge-graph-base

The **BuildDown base knowledge graph** — a template for giving any project a
**read-only, queryable knowledge graph (KG)**: durable institutional memory an AI
coding agent (or a human) can search before planning work, instead of
rediscovering past learnings, decisions, and tracker history.

Use this repo as a **template** (GitHub "Use this template", or the `bd-kg-create`
skill from [BuildDownAI/skills](https://github.com/BuildDownAI/skills)) to stand up
a `knowledge-graph-<your-project>` repo in minutes.

## What you get

- **Two-layer RDF graph** (rdflib + SHACL; Stardog optional):
  - **Spine** (deterministic, zero-LLM): repos, files, commits, PRs, people from
    git/GitHub, plus tracker issues/projects and their relation graph
    (parent/blocks/related) from Linear or Jira (via the tracker-data file).
  - **Semantic** (parsed, always provenanced): learnings and decisions from your
    docs (`docs/solutions/`, ADRs, plans), and implementation notes and planning
    notes from marked tracker comments — every node carries `prov:wasDerivedFrom`
    + `prov:wasGeneratedBy`, enforced by SHACL.
- **Hybrid search**: lexical + vector (fastembed, no PyTorch) fused with
  reciprocal rank fusion — robust to exact IDs *and* paraphrases.
- **A read-only MCP server** exposing `kg_hybrid_search` (preferred),
  `kg_search`, `kg_semantic_search`, `kg_neighbors`, `kg_provenance`, `kg_path`
  (HTTP mode is stateless by design — the orchestrator proxies each call as a single POST with no session; in HTTP mode the server loads the graph and embeddings index in the background at start so the first tool call does not pay the cold-load cost).
- **Git-diffable snapshots**: the binary graph stays untracked; a compact
  `snapshot/` digest + per-type parts make data changes reviewable in git.

## Quickstart

Requires **Python 3.10+**.

```bash
# 1. Create your repo from this template, then:
./setup.sh                      # venv + deps + build the graph
                                # (uses uv when installed, else venv + pip;
                                #  defaults build a small self-graph of this repo)

# 2. Point it at your project: edit sources.yml
#    - namespace:  https://kg.<your-org>.dev/   (set once, up front)
#    - code_repo:  your project's slug + local path
#    - trackers:   your Linear team(s) or Jira project(s) via --tracker-data
./setup.sh --tracker --secondary

# 3. Search from a terminal:
./.venv/bin/kg-query search "your first query"
./.venv/bin/kg-query search --hybrid "a prose query"   # lexical+vector, RRF-fused

# 4. Register the MCP server:
cp .mcp.json.example .mcp.json  # fill in __REPO_DIR__ (absolute) + __PROJECT_SLUG__
# list the same entry in your project repo's .mcp.json; restart your MCP client
```

The canonical refresh is `./setup.sh --tracker --secondary` (or
`kg-ingest build …`) — it rebuilds the graph **and** the vector index
in one pass. The MCP server loads the graph once at startup: **restart your MCP
client after a refresh**.

Installing the project (editable, via `uv sync` or `pip install -e .`) puts two
console scripts in the venv — **`kg-ingest`** (`build` / `embed` / `snapshot` /
`materialize`) and **`kg-query`** (`search`, with `--semantic` / `--hybrid` /
`--neighbors` / `--provenance` modes, and `serve` for the MCP server). The
`python -m kg_ingest.<module>` / `python -m kg_query.<module>` forms still work,
and `PYTHONPATH=.` is no longer needed anywhere.

## Source references

Each `code_repo` and `secondary_repos[]` entry in `sources.yml` accepts an optional `doc_exclude` field (a list of repo-relative path globs) to suppress specific files from being ingested as `kg:Doc` nodes — useful when a repo keeps duplicate doc copies (e.g., `stable/` and `latest/`) and you only want one indexed.

Each entry also accepts an optional `branch` field to pin the history branch read from the clone. When omitted, the clone's current `HEAD` branch is recorded. The ingest checks whether that branch is the repository's GitHub default branch and records the flag on the `kg:Repo` node.

### Repo history fields (KGB-42)

Every `kg:Repo` node now carries:
- `kg:historyBranch` — the branch the clone was read from (sources.yml `branch:`, else git `HEAD`)
- `kg:isDefaultBranch` — `true` when the history branch equals the GitHub default branch
- `kg:snapshotRef` — the full SHA of `HEAD` at ingest time

Every `kg:PullRequest` node now carries:
- `kg:baseRefName` — the target branch of the PR
- `kg:mergedAt` — merge timestamp (`xsd:dateTime`), when merged
- `kg:mergeCommit` — link to the `kg:Commit` node for the merge commit, when that commit is in the ingested history

### PR ingest cap and stats (KGB-42)

PR ingest has **no default cap**: it lists every pull request with `gh api --paginate`. `--max-prs N` caps it (`0` skips PRs); a cap is **reported** in the stats (`prs_total`, `prs_ingested`, and `prs_omitted_reason` when any PRs were dropped). `pr_pages_fetched` is `ceil(prs_total / 100)`.

Fetching the comments, reviews and review threads of every PR costs GraphQL points, so `--pr-cache FILE` (also accepted by `refresh`) reads a gzip JSON cache of earlier PR details. Only a PR that is new to the cache, whose REST `updated_at` changed, or that is still open is fetched again; the rest reuse the cached detail, and the graph is the same with or without the cache. The updated cache is written to `ai-output/pr-cache.json.gz`, also when a run fails, and leaves out any PR whose fetch failed. A missing, unreadable or other-version cache logs `KG_PR_CACHE: ignored (<reason>)` and the run fetches all details. Stats per repo: `pr_details_fetched` and `pr_details_cached`. Each PR node also carries `dcterms:created` (REST `created_at`). The orchestrator must keep `ai-output/pr-cache.json.gz` between refreshes and pass it back with `--pr-cache`; without it every refresh fetches all PR details. Tracker issues and tracker comments carry `dcterms:created` when the export has `createdAt`; a missing or unparsable value writes no triple.

Repos listed more than once across `code_repo`, `secondary_repos`, and `self_ingest` are deduplicated by slug: the first occurrence wins and repeats are recorded in `ai-output/source-results.json` as `skipped` with reason `duplicate of <first source>`.

### History search (KGB-42)

`kg_repo_history(repo, branch?, since?, until?, pr?, kind?, limit?)` — new MCP tool that returns commits and/or merged PRs for a repo. Filter by branch, date range, or a specific PR number. Also findable via `kg_search`: PR titles and repo names now match keyword queries.

## Layout

```
sources.yml            # THE source manifest (edit this first; includes namespace)
                       # Set KG_NAMESPACE env var to override namespace: in sources.yml.
ontology/              # kg.ttl (classes/predicates) + shapes.ttl (SHACL provenance invariant)
kg_ingest/             # spine + semantic + tracker ingesters, embeddings, snapshot writer
kg_query/              # store seam (rdflib|Stardog|StardogRunStore), read tools, hybrid search, MCP server
docs/design/           # how the ingest works, semantic + hybrid search design
learnings/             # the improvement loop's inbox — accept / decline / defer, see CONTRIBUTING.md
tests/                 # mechanical validation: SHACL invariant, tools, search
pyproject.toml         # canonical dependency list (uv; uv.lock pins the resolve)
setup.sh               # one-shot: venv (uv or pip) + deps + build
```

### Design docs index

| Doc | Topic |
|---|---|
| [ingest.md](docs/design/ingest.md) | Spine + semantic ingest pipeline |
| [semantic-search.md](docs/design/semantic-search.md) | Semantic search design |
| [hybrid-search.md](docs/design/hybrid-search.md) | Hybrid search (lexical + vector, RRF) |
| [snapshot-guard.md](docs/design/snapshot-guard.md) | Snapshot guard rule (`kg-ingest guard`) |
| [refresh-rail.md](docs/design/refresh-rail.md) | The refresh rail from the KG repo's side: flow, dry-run and PR check, contracts, one-time setup, sidecar liveness |

## Keeping a downstream KG current

Your KG repo should track this base via a git remote (forks of a public repo
must be public, so private KGs use a remote instead):

```bash
git remote add upstream https://github.com/BuildDownAI/bd-knowledge-graph-base.git
git fetch upstream && git merge upstream/main
```

Your business config (`sources.yml`, `snapshot/`, `out/`) never conflicts — the
base never ships real bindings or data.

## Snapshot parts and the 50 MB piece cap

Each `snapshot/parts/<type>.nt` file holds the sorted N-Triples for one subject type
(issue, comment, commit, …). When a type grows beyond **50 MB** (e.g. a large commit
history), `write_parts` splits it into numbered pieces: `commit.00.nt`, `commit.01.nt`,
…. The piece count is the smallest power-of-two that keeps every piece under the cap.
Every triple for a given subject IRI always lands in the same piece (chosen by a stable
`sha256(iri)` hash), so unchanged subjects produce byte-identical piece files.

Readers that glob `*.nt` (`materialize_graph`, `copy_parts`, `NtPartsStore`) load all
pieces automatically with no code change. Guard rules use the **logical name**
(`<type>.nt`) by aggregating piece line counts before comparison, so `commit.00.nt` +
`commit.01.nt` are evaluated as `commit.nt` — no accept-new-baseline is needed.

After `write_parts`, the ingest checks every file under `snapshot/` and **aborts with a
clear error** if any file exceeds **95 MB** (e.g. a single subject whose triples exceed
the cap, or `embeddings.npz` growing unexpectedly). This fires before the push so
GitHub never sees the oversized file.

## Serving from Stardog Run

### Building a package with `kg-ingest package`

Before the orchestrator can import the graph into Stardog, build a self-contained package from
the committed snapshot parts:

```bash
kg-ingest package --out /tmp/kg-package --database kg_stardog_db
```

This reads `snapshot/parts/*.nt`, builds `ontology.ttl` (with `rdfs:domain/range` converted to
`schema:domainIncludes/rangeIncludes` for Stardog's reasoner), one named-graph file per part, and
the card index files for semantic search. It writes `kit.yaml`, `package.json`, and `data/*.nt`
into `--out`. No network call or token is needed.

The `--database` value is the Stardog database name (the orchestrator passes it; see AII-1987).
The kit alias is derived from `knowledge_graph.name` in `sources.yml` with `-` changed to `_`.
The orchestrator writes `name` and `label` into `sources.yml` before calling this command, so
those fields are deployment-specific.

Set `KG_BACKEND=stardog_run` to serve queries from a [Stardog Run](https://www.stardog.com/stardog-run/)
serverless endpoint instead of a local graph file.

| Variable | Meaning |
| -- | -- |
| `KG_BACKEND=stardog_run` | Selects this store |
| `KG_STARDOG_RUN_TOKEN` | Run API token. Required in token mode; a missing token raises a `RuntimeError`. Not read in password mode |
| `KG_STARDOG_ENDPOINT` | Query address of the endpoint, must start with `https://`. Password mode only |
| `KG_STARDOG_USER` | Stardog user. Password mode only |
| `KG_STARDOG_PASSWORD` | Password of that user. Password mode only |
| `KG_STARDOG_DB` | Database name. Required in both modes |
| `KG_STARDOG_RUN_ENDPOINT` | Endpoint name. Optional; necessary only if the token lists more than one endpoint |
| `KG_STARDOG_DATASET` | IRI sent as `default-graph-uri`. Optional, both modes; not set means the database default graph |
| `KG_STARDOG_RUN_CONSOLE` | Console URL. Optional; default `https://console.stardog.run` |

**Sign-in mode:** When `KG_STARDOG_ENDPOINT`, `KG_STARDOG_USER` and `KG_STARDOG_PASSWORD` are
all set and not empty (after white space is stripped), the store is in password mode: it sends
HTTP basic authentication straight to the query address, makes no console call and does not read
`KG_STARDOG_RUN_TOKEN`. A user with a role on one database reaches only that database and needs no
console access. Otherwise the store is in token mode. These three variable names also configure
`KG_BACKEND=stardog`; under `stardog_run` they mean the Run query address and its credentials.
`KG_STARDOG_DATASET=tag:stardog:api:context:all` reads every named graph of the database.

**Billing and wake:** Every query request to Stardog Run is billed. In token mode an inactive
endpoint wakes on the first token-exchange request (`POST /api/token`) and may take up to 2
minutes; the store retries that call for up to 5 minutes before raising. In password mode the
first query wakes the endpoint: the endpoint holds that request without an answer, and the store
retries a timeout or a connection error for up to 5 minutes before raising.

**Dataset alias:** For a Knowledge Graph installed via the Stardog catalog, the database default
graph is empty. Set `KG_STARDOG_DATASET` to the alias graph, for example
`tag:stardog:kit:alias:builddown_kg`. Without it, all queries return empty results.

**Semantic and hybrid search:** When `KG_BACKEND=stardog_run`, `kg_semantic_search` and
`kg_hybrid_search` run entirely inside the database using Stardog's semantic FTS index —
no `embeddings.npz` is read and no local embedding model is loaded. The graph must have the
card predicates (`kg:cardText`, `kg:cardTitle`, `kg:cardType`, `kg:cardSnippet`) written by
the publish step; without them, search returns empty results. The lexical leg of
`kg_hybrid_search` matches the same six node types as `kg_search`: Learning, Decision,
ImplementationNote, PlanningNote, PullRequest, and Repo.

**Creating a token:** Open the endpoint's detail page in the Stardog Run console, go to
"Endpoint API tokens", and create a token. Or use the CLI:

```bash
sd api-token create --endpoint NAME --name kg --days 90
```

## Host sizing

`kg_ingest.materialize` loads every `snapshot/parts/*.nt` into one in-memory rdflib
graph before it writes `out/graph.trig` (about 270 MB resident at ~31k quads). The
serving sidecar holds the fastembed model (300–400 MB) at the same time. Size hosts by
the path that runs on them:

| Path | Minimum host memory |
|---|---|
| Serve only (materialize at image build) | 512 MB |
| In-place refresh beside the serving sidecar, ≤ ~40k quads | 1 GB |
| In-place refresh via `--direct` + `KG_BACKEND=nt_parts` (no rdflib re-serialization) | 512 MB (`copy_parts` peak RSS ≈ 28 MB at ~30k triples — no rdflib parse) |

Materialize prints its peak RSS on every run; when a refresh dies with a bare
"Command failed" and the host log shows an OOM kill, that line is the number to size against.

## Running the tests

```bash
pip install -r requirements-dev.txt
pytest
```

Network-dependent tests (HTTP server smoke, docsite crawler, MCP source) are skipped by
default. To run them:

```bash
KG_TEST_NETWORK=1 pytest
```

Run a single file: `pytest tests/test_query.py -v`

## Improving the base — the learnings loop

Operating a KG teaches you things the base should absorb (ingest failure
classes, classifier misses, portability gaps). Contribute them as small,
**sanitized**, time-based learning notes PR'd into `testing` — see
[CONTRIBUTING.md](CONTRIBUTING.md) and [learnings/README.md](learnings/README.md).

## License

Apache-2.0 — see [LICENSE](LICENSE).
