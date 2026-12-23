# EVE Market Tools — developer notes

## Pre-ship review (MANDATORY — never skip)

Do **not** ship straight from green tests. Before any push, run a review pass
over the full diff since the last released tag (`git diff <last-tag>..HEAD`):

1. Spawn read-only review subagents on the **gemma** model (`basalt/gemma4`)
   with split scopes so each goes deep — e.g. server/Python + tests, frontend
   JS/CSS, docs/README. Reviewers report findings; they never fix.
2. Triage every finding. Fix what's real, re-run `pytest tests/`, and only
   then do the version bump + tag + push below. If the review forces fixes
   after a push already went out, they ride the next patch bump — don't
   rewrite published tags.

⚠️ **Never pause to ask for explicit approval to run this gate or to ship.**
Once a batch is complete and tests are green, go straight through
review → triage/fix → bump → tag → push without waiting for the user's
sign-off. Ending a batch with "say the word and I'll review/ship" is a
process violation — the word is assumed (user directive, 2026-12-22).

## Reviews
- Use the `reviewer` subagent only once a batch of changes is complete, not after each edit.
- When you invoke it, wait for its verdict. Do not read files, run tools or continue other work until it returns.
- Then address its findings in one pass and, if needed, request one re-review.
- When you spawn multiple review subagents, the same applies: wait for every one to return before continuing.

## Writing — humanizer skill is mandatory

Whenever you write prose, run it through the `humanizer` skill (load it with the
skill tool, id `humanizer`) before it ships. The strict case is anything an end
user reads — UI strings, tooltips, empty states, error messages, README,
release notes — and frontend text in particular gets the full treatment; no
user-facing copy leaves without a humanizer pass. Standing user directive
(2026-12-22).

The skill is installed in the personal skills dir
(`~/.claude/skills/humanizer/SKILL.md`), so it is available in every session
and every project, not just this repo. Upstream is
https://github.com/blader/humanizer if it ever needs reinstalling.

## Frontend — skills always in play

Using these skills is a standing requirement, not an option. Whenever work
touches the frontend (HTML/CSS/JS, panels, status bars, anything a user sees
in the browser), all three below fire — installed in the personal skills dir
(`~/.claude/skills/`):

- **`frontend-design`** (Anthropic) — design direction and craft, the baseline
  for building. Load it when building or reshaping UI so new pieces carry the
  app's existing identity instead of drifting into generic AI patterns; for
  small fixes, apply its restraint/craft principles rather than running the
  full plan pass. Its UI-copy section pairs with the humanizer rule above.
- **`impeccable`** (pbakaus) — critique, polish, and hardening. Load it when
  reviewing or finishing UI: run `critique` or `polish` over the diff, and
  `audit`/`harden` when errors, edge cases, or accessibility are in scope.
  Fold its findings into the pre-ship review gate and triage them like any
  other review output. Its reference files also cover targeted moves
  (`clarify` for copy, `layout`, `typeset`, `animate`, …) — read the matching
  `reference/<command>.md` when one fits.
- **`humanizer`** — every piece of user-facing copy gets a pass (see above).

A repo-level OpenCode plugin at `.opencode/plugins/skill-gate/` enforces this
mechanically: its `context` hook restates the mandate in every agent-loop model
call. If the skill list changes, update both this section and the plugin text.

Impeccable is a skill-only copy: no edit hook, no engine auto-download. Set
`IMPECCABLE_OFFLINE=1` (and `IMPECCABLE_NO_UPDATE_CHECK=1`) so nothing calls
home — no telemetry, no report uploads, no engine fetch.

⚠️ Install impeccable only from https://github.com/pbakaus/impeccable (folder
`.claude/skills/impeccable`). A fake malware skill named `impeccable` has
circulated on skill registries — never install it from a registry search.

(`web-design-guidelines` was removed 2026-12-22: impeccable's `audit` covers
the same ground, and two audit layers just duplicate findings. Don't re-add
it.)

## Skills maintenance

Keep the three skills above current. A monthly automation (cron, first of the
month, 09:00 Europe/Zurich) compares each install against upstream, re-downloads
byte-exact wherever files changed, and updates the stamp below:

- `humanizer` — single `SKILL.md` from https://github.com/blader/humanizer
- `frontend-design` — `SKILL.md` + `LICENSE.txt` from https://github.com/anthropics/skills
- `impeccable` — the whole `.claude/skills/impeccable` folder from
  https://github.com/pbakaus/impeccable (SKILL.md + reference/ + scripts/)

Last refreshed: 2026-12-22 (all three installed byte-exact from upstream;
impeccable 62/62 files size-verified).

## Releases

**One version bump per push, NOT per commit.** A version corresponds to a *release*
(one Docker image, one `latest`), not to an individual commit. The UI reads
`__version__` directly — if it is not updated, the version badge in the browser will
not change — so every push that ships behaviour changes must carry exactly one bump.

### What `x.y.z` means

- **`z` (patch)** — the default. Bump `z` for essentially everything: bug fixes,
  refinements, small user-visible tweaks, internal changes, most feature work. Unless a
  release clears the bar for a `y` bump below, it increments `z`.
- **`y` (minor)** — bump `y` (and reset `z` to 0) only for a *big* release: a new
  feature or capability, a large or sweeping change, a major user-visible change, or a
  significant rewrite. This is the exception, not the norm.
- **`x` (major)** — left alone unless there's a genuinely huge, deliberate milestone;
  don't reach for it without the user's say-so.

When in doubt, bump `z`. A batch that collates several small fixes is a `z` bump even
if there are many commits; it's the *size/nature of the change*, not the commit count,
that decides `y`.

### While working (before a push is requested):

Commit freely. A workstream can be many commits — split them however makes the history
readable (one per logical fix is fine). **Do NOT bump `__version__` on each commit and
do NOT put `vX.Y.Z:` in every commit message.** Those intermediate commits are just
work-in-progress; use plain descriptive messages (e.g. `Fix notes autosave data loss`).
Do run `pytest tests/` as you go — all tests must pass.

⚠️ **A pre-commit hook contradicts this — bypass it for WIP commits.** The repo sets
`core.hooksPath = .githooks`, and `.githooks/pre-commit` blocks any commit that stages
`lp-web.py` unless `__version__` differs from HEAD — i.e. it demands a bump per
*commit*, which is NOT the release model above (one bump per *push*). WIP commits that
touch `lp-web.py` are expected to carry no bump, so land them with
`git commit --no-verify`. The single versioned commit you make before a push (it changes
`__version__`) passes the hook normally — no bypass needed there.

### When the user asks to push ("push", "ship it"):

Collate everything since the last released tag into a *single* release:

1. Pick the next version `x.y.z` for the whole batch (one bump for all the commits).
2. **Update `__version__ = "x.y.z"`** in `lp-web.py` (near the top) — what the UI shows.
3. Run `pytest tests/` — all must pass.
4. Commit the bump with message `vx.y.z: <summary of the batch>` (a short summary line;
   the body can bullet the notable changes). This is the only versioned commit.
5. Tag that commit and push the branch + that one tag together:

```
git tag v1.2.3 <sha>
git push origin master v1.2.3
```

Once the branch + tag are pushed you're done — no need to watch the docker.yml run
finish. The build is reliable for a single-tag push; only go check `gh run list
--workflow=docker.yml` if something later looks wrong (e.g. `latest` seems stale).

There is normally only **one** new tag per push now, so the multi-tag ordering hazard
below rarely applies — but the rule still holds if you ever have more than one.

⚠️ **Never push more than one new `vX.Y.Z` tag in a single `git push` command**, and
never use `git push origin master --tags`. The Docker workflow tags every build
`latest` in addition to its version tag; pushing several tags at once makes GitHub
kick off multiple workflow runs concurrently with no guaranteed ordering between them,
and whichever run's `docker push` finishes last wins the mutable `latest` tag — so
`latest` can end up pointing at an *older* release even though every run reports
success. (Confirmed: pushing v1.49.0 and v1.50.0 together left `latest` == v1.49.0's
image until v1.50.0's run was manually re-triggered alone.) Separately, pushing more
than three new tags in one push makes GitHub trigger **no** tag workflows at all for
that push. If for some reason you do have multiple tags to ship, push them ONE AT A
TIME, waiting for each Docker run to finish before the next. To re-trigger a tag whose
workflow didn't run, delete it on the remote and re-push it:
`git push origin :refs/tags/vX.Y.Z && git push origin vX.Y.Z`. If `latest` ever looks
wrong, compare digests (`docker manifest inspect ghcr.io/.../eve-market-tools:latest`
vs the newest version tag) and fix by re-running just that tag's workflow
(`gh run rerun <run-id>`) once no other docker.yml run is in flight.

The Docker image is only built on `v*` tag pushes (e.g. `v1.63.0`), but the registry
tags it produces drop the `v`: each published image gets `latest`, `sha-<commit>`, and
`x.y.z` (e.g. `1.63.0` — not `v1.63.0`). Use the `v` form for git tags and GitHub
releases, and the bare form when pulling from `ghcr.io` or comparing digests.

## Tests

```
pytest tests/
```

All changes need corresponding tests in `tests/`.

Tests cannot reach the internet: `tests/conftest.py` refuses every non-loopback
connection, so a test that forgets to stub an ESI/Fuzzwork/zKillboard fetch fails at
once, naming the host (that is what made `TestIndDetailSimMeTe` flaky). Stub the fetch
helper with `monkeypatch`. To find who's calling out when a test is slow or fails
oddly, run it with `NET_TRACE=1 pytest … -s` to print each attempt's stack.

## Git / push

Either remote works — `git remote -v` shows which one this checkout uses. Both
authenticate as the personal `fabianofrancesconi` account:

- **SSH** (`git@github.com:fabianofrancesconi/eve-market-tools.git`) — the local
  SSH key authenticates.
- **HTTPS + gh CLI** (`https://github.com/fabianofrancesconi/...`) —
  `gh auth setup-git` sets `credential.https://github.com.helper` to
  `gh.exe auth git-credential`, so pushes authenticate via the gh CLI login.
  Check `gh auth status`: it must show `fabianofrancesconi` (verified working
  for the v1.173.21 push, 2026-12-22).

Push directly, one tag per push (see the ⚠️ note above):

```
git push origin master v1.2.3    # first push: branch + one tag
git push origin v1.2.4           # second tag alone
```

⚠️ Plain HTTPS *without* the gh helper falls back to a stale `fabiano_adobe`
keychain credential (Adobe work account) that lacks push access and fails with
403. If you ever see a 403: run `gh auth setup-git` and re-check `gh auth
status`, or switch the remote to SSH
(`git remote set-url origin git@github.com:fabianofrancesconi/eve-market-tools.git`).

## Production Postgres (Railway)

Prod state lives in Railway Postgres, **not** the volume's JSON files — the file
paths (`IND_*_PATH` under `CACHE_DIR`) are only used when `DATABASE_URL` is unset
(legacy single-user mode). On the deploy, `pg_store.enabled()` is true, so every
account-scoped blob is a row in the `mono_kv` table keyed `"<name>:<account_id>"`
(JSONB `value` column). Tables are `mono_*`-prefixed (`mono_kv`, `mono_accounts`,
`mono_user_settings`, …).

Connect **without exposing the password on the command line** (the auto-mode
classifier blocks inline prod credentials). The Postgres service has **no public
TCP proxy** (so no `DATABASE_PUBLIC_URL`), and its `DATABASE_URL` points at the
internal `postgres.railway.internal`, unreachable from outside, so the old
`railway run --service Postgres ... psql "$DATABASE_PUBLIC_URL"` recipe no longer
works. Use **`railway connect Postgres`**: it opens an SSH tunnel to the service
(using your local SSH key) and runs `psql` through it, so nothing is public and no
password touches the command line. Since CLI 5.71 it doesn't need a TTY: pipe the
SQL in on stdin. The CLI must be linked to the project's production environment
(`railway status` to check; it authenticates via the user's own login). Treat it
as **read-only**: SELECTs only.

```
# what account-scoped blobs exist + when each last changed (human-readable)
echo "SELECT key, pg_column_size(value) AS bytes, updated_at FROM mono_kv
      WHERE key LIKE 'ind_%' ORDER BY key;" | railway connect Postgres

# dump one blob to a clean JSON file
printf '%s\n' '\set QUIET on' '\pset format unaligned' '\pset tuples_only on' \
  "SELECT value FROM mono_kv WHERE key='ind_sell_ledger:<account_id>';" \
  | railway connect Postgres 2>/dev/null > /tmp/ledger.json
```

Output hygiene: the tunnel messages ("Using SSH key…", "Opening SSH tunnel…") and
the CLI's config-as-code deprecation warning go to **stderr**, so `2>/dev/null`
drops them. psql echoes every `\pset` ("Output format is unaligned.") on stdout
unless `\set QUIET on` comes first. With all three meta-commands the output is
just the value, ready for `json.load`.

For longer queries, put the SQL (meta-commands first) in a file and redirect it
in: `railway connect Postgres < query.sql 2>/dev/null`. To pull one product across
blobs in a single round trip, build the JSON server-side, e.g. one product's
tracked builds (the blob is a JSON array; strip the bulky `snapshot`):

```
SELECT jsonb_agg(e - 'snapshot') FROM mono_kv k, jsonb_array_elements(k.value) e
WHERE k.key = 'ind_tracked_builds:<account_id>' AND e->>'product_type_id' = '<type_id>';
```

Account ids: `SELECT key FROM mono_kv WHERE key LIKE 'ind_tracked_builds:%';`.

Key blobs: `ind_tracked_builds:<aid>` (build snapshots, a JSON array),
`ind_sell_ledger:<aid>` (per-product wallet sell fills — `{str(type_id):
[{transaction_id, ts, units, price}]}`), `ind_observed_ledger:<aid>` (order-diff
partial fills — `{str(type_id): [{event_id, ts, units}]}`),
`ind_listed_units:<aid>` (`{str(char_id): {str(type_id): volume}}`).

The MCP `railway` tools (list_projects/services/variables, get_logs, tcp proxies)
work too; `railway logs --service eve-market-tools` tails the app.
