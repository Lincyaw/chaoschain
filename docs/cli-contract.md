# chaoschain CLI contract

This document is the canonical contract for the `chaoschain` CLI. The
implementation in `src/chaoschain/cli/` MUST match this document; the
test suite asserts the most load-bearing pieces.

## Command tree

```
chaoschain
├── card list
├── card get <id>            (--at <commit>)
├── card add <file|dir>      (--force, --no-commit, --strict)
├── card rm <id>             (--no-commit; needs --yes)
├── card validate <path>
├── card history <id>        (--limit)
├── card show-at <id> <commit>
├── card rollback <id> <commit>   (--no-commit; needs --yes)
├── library stats
├── library chains           (--max-hops)
├── library search           (--emits, --observes, --text)
├── proposal new <file>      (--no-commit)
├── proposal list            (--status open|applied|rejected|superseded)
├── proposal get <pid>
├── proposal endorse <pid>   (--source, --observed-at, --chaos-run-id,
│                             --confirmed-in-chaos / --not-confirmed,
│                             --note, --no-commit)
├── proposal apply <pid>     (--no-commit; needs --yes)
├── proposal reject <pid>    (--reason, --no-commit; needs --yes)
├── vocab list
├── vocab show <predicate>
├── version
└── dump-schema
```

Depth is capped at three levels (binary + group + verb).

## Global flags

These attach to the root command and apply to every subcommand:

| Flag             | Meaning                                                              |
|------------------|----------------------------------------------------------------------|
| `--cards-root P` | Card tree root. CLI > env `CHAOSCHAIN_CARDS_ROOT` > `./cards`.       |
| `--format X`     | `text` (default) or `json`. Stable JSON shapes documented below.     |
| `--quiet`        | Suppress informational stderr. Errors still print.                   |
| `--yes`          | Confirm destructive ops (`card rm`, `card rollback`).                |
| `--dry-run`      | Predict the action, perform no writes, exit 0.                       |
| `--read-only`    | Hard-disable write paths; any write attempt exits 4.                 |

Place them before the subcommand, e.g. `chaoschain --format json card list`.

## Output channels

* **stdout** — data only. In JSON mode, exactly one JSON value with one
  trailing newline.
* **stderr** — informational and error messages. Suppressed by `--quiet`
  in text mode (errors always print). In JSON mode, structured errors
  go to stderr as `{"error": {...}}`.
* **exit code** — see table below.

`<cmd> 2>/dev/null` should give clean data; `<cmd> >/dev/null` should
give clean info/errors.

## Exit codes

| Code | When                                                                |
|------|---------------------------------------------------------------------|
| 0    | Success.                                                            |
| 2    | Argument / syntax error (Typer's default).                          |
| 3    | Not found (unknown card id, missing file path).                     |
| 4    | Permission / `--read-only` violation.                               |
| 5    | Conflict (`card add` to existing id without `--force`).             |
| 6    | Refused for safety (destructive op without `--yes`, or proposal apply below threshold). |
| 7    | Environment error (cards root missing, git unavailable).            |
| 10   | Validation error (schema rejection).                                |
| 11   | Git operation failed (other than unavailable).                      |

In a batch (`card add <dir>`) the worst exit code wins, with priority
`10 > 5 > 11`.

Defined as named constants in `chaoschain.exit_codes`.

## JSON output schemas

```jsonc
// card list
{"cards": [{"id":"FC-0001","name":"...","class":"resource_leak","path":"cards/..."}]}

// card get <id>          (and card show-at when --format json)
{"id":"FC-0001","card":{...},"path":"..."}              // card get / get --at
{"id":"FC-0001","card":{...},"path":"...","at":"abc"}   // card get --at <commit>

// card history <id>
{"id":"FC-0001","revisions":[{"commit":"...","short":"abcdef0123","author":"...","date":"ISO8601","subject":"..."}]}

// card add (single-file success)
{"action":"add"|"update","id":"FC-0001","path":"cards/...","committed":true|false,"commit":null}

// card add --dry-run (single-file)
{"action":"add"|"update","id":"FC-0001","would_write":"cards/...","conflicts":[]|["FC-0001"]}

// card add (directory / batch)
{"results":[{"path":"...","ok":true,...},{...}]}

// card rm
{"action":"remove","id":"FC-0001","committed":true|false}

// card rm --dry-run
{"action":"remove","id":"FC-0001","would_delete":"cards/..."}

// card rollback
{"action":"rollback","id":"FC-0001","to":"<sha>","committed":true|false}

// card validate
{"files":[{"path":"...","ok":true,"errors":[]}],"total":N,"errors":N}

// library stats
{"cards":N,"predicates_emitted":N,"predicates_observed":N,"bridgeable_predicates":N,"connectivity_ratio":F}

// library chains
{"chains":[["FC-0001","FC-0002"]]}

// library search
{"matches":[{"id":"...","class":"...","name":"..."}]}

// vocab list
{"resource_classes":["compute",...],"operations":["exhausted",...]}

// vocab show <predicate>
{"predicate":"app_resource.connection_pool.exhausted","valid":true,"resource_class":"app_resource","object":"connection_pool","operation":"exhausted","modifier":null}
{"predicate":"foo.bar.baz","valid":false,"error":"..."}

// proposal new
{"action":"new","id":"PR-0001","kind":"amend","target":"FC-0001","title":"...","status":"open","created_at":"...","endorsements":0,"distinct_sources":0,"distinct_confirmed_sources":0,"path":"proposals/open/PR-0001.yaml","committed":true|false,"commit":null}

// proposal list
{"proposals":[{"id":"PR-0001","kind":"amend","target":"FC-0001","title":"...","status":"open","created_at":"...","endorsements":N,"distinct_sources":N,"distinct_confirmed_sources":N}]}

// proposal get
{"proposal":{...full body...},"path":"proposals/open/PR-0001.yaml"}

// proposal endorse
{"action":"endorse",...same summary fields as list...,"path":"...","committed":...,"commit":...}

// proposal apply
{"action":"apply","id":"PR-0001","kind":"amend","target":"FC-0001","card_path":"cards/...","card_commit":"...","proposal_path":"proposals/_applied/PR-0001.yaml","proposal_commit":"...","card_id":"FC-0001"}

// proposal apply --dry-run
{"action":"apply","id":"PR-0001","kind":"amend","target":"FC-0001","would_apply":true,"threshold":N,"confirmed_sources":["src1","src2"]}

// proposal reject
{"action":"reject","id":"PR-0001","path":"proposals/_rejected/PR-0001.yaml","committed":...,"commit":...}

// version
{"name":"chaoschain","version":"0.1.0","schema_versions":{"fault_card":1}}

// dump-schema
{"commands":[{"name":"card add","help":"...","args":[...],"options":[...]}, ...]}
// each option: {"name":"--format","type":"enum","choices":["text","json"],"default":"text","required":false,"help":"..."}

// errors (stderr, in --format json mode)
{"error":{"type":"...","message":"...","exit_code":N}}
```

## Environment variables

* `CHAOSCHAIN_CARDS_ROOT` — fallback for `--cards-root` (CLI flag wins).
* `CHAOSCHAIN_PROPOSAL_THRESHOLD` — minimum distinct *confirmed-in-chaos*
  endorsements required for `proposal apply`. Overrides `chaoschain.toml`.
  Default 2.

## Proposal model

Proposals live as a sibling to `cards/`:

```
proposals/
  open/         — accepting endorsements, not yet applied
  _applied/     — frozen, kept for audit
  _rejected/    — frozen, kept for audit
  _superseded/  — replaced by a later proposal
```

A proposal is a YAML document with `id`, `kind` (`amend` / `new` /
`deprecate`), `target` (FC id), `title`, `rationale`, `created_at`,
`patch` (mapping merged into the target on apply, or full card body for
`kind=new`), `evidence[]`, and `endorsements[]`. See
`src/chaoschain/schemas/proposal.py` for the authoritative schema.

The apply gate is `len(distinct_confirmed_sources) >= threshold`. The
threshold resolves env > `[proposals].threshold` in `chaoschain.toml` >
default 2. Endorsements are de-duplicated by `source` on write — the
same source endorsing again updates rather than stacks.

`amend` patch semantics: nested dicts merge; lists are *replaced*, not
concatenated. The patch must not change the card's `id`. `evidence[]`
that should remain is restated in the patch (the proposal file itself
preserves the audit trail).

## Stability

Breaking changes to this contract bump the package version's minor
component (pre-1.0) and are called out in the changelog.
