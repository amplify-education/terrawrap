# Changelog

All notable changes to this project will be documented in this file.

The format follows [Keep a Changelog](http://keepachangelog.com/en/1.0.0/)
and this project adheres to [Semantic Versioning](http://semver.org/spec/v2.0.0.html).

## \[0.12.5\] - 2026-12-22

### Added

- `apply` and `destroy` runs that report to an audit API now also send the plan's add, change and
  destroy counts while the run is in progress, as soon as terraform prints its `Plan:` summary
  (`POST /plan_info`, once per URL in `audit_api_url` for each attempt). The posts run on a
  background thread with a 5s timeout and no retries, so they never delay terraform's output, and
  the final audit update waits at most 2s for them. An audit API without that endpoint is
  unaffected; failures are only logged at debug level.

## \[0.12.4\] - 2026-12-22

### Fixed

- Relaying a command's output no longer uses a full CPU core while the command is running but
  printing nothing. The relay loop now waits up to 50 ms for the command to exit before checking
  for output again; it does not wait while there is output to read.

## \[0.12.3\] - 2026-11-19

### Changed

- Runtime dependency ranges in `requirements.txt` now use the compatible-release `~=` form,
  and patch-level floors are dropped. The `networkx` floor is raised to 3.4 and the `gitpython`
  floor to 3.1; the `amplify-aws-utils` floor stays at 0.5.1 and gains a `<1` ceiling.
  `networkx` and `amplify-aws-utils` allow releases that need Python 3.11+; pip installs the
  newest release each Python supports.

## \[0.12.2\] - 2026-11-18

### Security

- The version-check cache no longer reads pickled data from the shared temp
  directory. It used `diskcache` at `/tmp/terrawrap_version_cache`, which unpickles
  its entries (CVE-2025-69872, no fixed release), so on a shared host another
  account could create that directory first and run code in the next terrawrap
  command. The lookup is now stored as plain JSON in the user's own cache directory
  (`$XDG_CACHE_HOME/terrawrap/version.json`, default
  `~/.cache/terrawrap/version.json`). A missing, stale, or malformed file is treated
  as a miss, and a cache that can't be written just means a PyPI lookup each run.

### Fixed

- The `bin/tf_validate` unit tests no longer call PyPI and write the real version-check
  cache; they stub the version check like the other `bin/` tests.

### Removed

- The `diskcache` dependency.

## \[0.12.1\] - 2026-11-17

### Removed

- Live log-chunk streaming of `apply`/`destroy` output to the audit API (`POST /log_chunk`), added in
  `0.11.7`. The audit API still receives the full output in the final `update_audit_info` call; it just no
  longer sees it while the run is in progress.

## \[0.12.0\] - 2026-11-11

### Added

- `tf` now runs `init` automatically when a directory's backend has never been initialized, then runs the
  requested command. Commands that read the backend (`apply`, `destroy`, `plan`, `output`, `state`, …) initialize
  up front, when Terrawrap can parse the backend block, so the audit API never records the failed first attempt
  and stdout holds only the command's own output; other commands (except `init`, `console` and `import`)
  initialize after terraform reports `Initial configuration of the requested backend`, and commands that never
  need a backend (`fmt`, `validate`, `version`, `get`, `test`) are not initialized up front. A changed backend is never
  initialized automatically. Opt out with `--no-auto-init` or `auto_init: false` in `.tf_wrapper`; the
  `auto_init` key needs terrawrap 0.12.0+, and older releases reject a `.tf_wrapper` that sets it. When Terrawrap
  manages the backend, the init uses the same arguments as `tf <directory> init` except `-upgrade`, so the lock
  file is honored. The init runs with `-input=false` and writes its banner and output to stderr, so stdout stays
  parseable for commands such as `output -json`.

### Changed

- Auto-init is on by default: a never-initialized backend that used to fail now initializes and continues.
  Opt out per run with `--no-auto-init` or per directory with `auto_init: false`.
- `process_arguments` in `bin/tf` returns a sixth value, `skip_auto_init`.

### Fixed

- `test_version.py` no longer fails intermittently when test processes run concurrently (e.g. `tox -p`). The
  `get_latest_version` tests read and wrote the on-disk version cache shared by every process; they now call the
  unmemoized function.
- `tox -p` no longer fails intermittently with `sqlite3.OperationalError: unable to open database file`. Every
  env wrote the same coverage data file; each env now has its own.

## \[0.11.9\] - 2026-10-21

### Fixed

- Live log-chunk streaming no longer stalls the terminal during `apply`/`destroy`.
  `_chunk_callback` POSTed each chunk synchronously, on the same loop that relays
  terraform's output to the screen, and opened a new connection every time — a fresh
  DNS lookup, TCP connect and TLS handshake per chunk, per configured audit URL.
  Measured against `terraform-audit-api`, a POST on a new connection takes a median
  of 2.1s against 0.15s on a pooled one, so the three audit URLs configured for that
  directory parked the relay for roughly 6s per flush, against a
  `CHUNK_FLUSH_INTERVAL` of 5.0s. Once
  a flush ran past that interval the next decoded byte triggered another, so for
  stretches the output advanced about one character per flush: a 146 KB plan took
  ~40 minutes to reach the terminal while terraform itself had already finished and
  was waiting at the confirmation prompt.

  Chunks are now handed to a single poster thread through a queue, so the relay loop
  never waits on the network, and that thread reuses one `requests.Session` for the
  whole run so connections are pooled instead of renegotiated. The thread is drained
  before the final audit-status update and is bounded by `CHUNK_POST_JOIN_TIMEOUT`
  (30s), past which the poster discards whatever is still queued rather than racing
  that update — the complete output is posted by the closing `_post_audit_info`
  regardless.

  `last_flush` is also stamped after the flush rather than before, so a slow flush
  cannot leave the interval already expired on the next byte.

- A run builds one `BotoAWSRequestsAuth` per audit URL and one git root, instead of
  one of each per chunk. The signer's constructor resolves credentials, which under
  ECS container credentials is a call to the task's credential endpoint, and
  `get_git_root` forks a `git` process; an apply printing a few thousand lines to
  three audit URLs paid both several hundred times, against a credential endpoint
  shared with terraform's own AWS provider. The signer re-reads credentials per
  request through `get_frozen_credentials`, so it still refreshes across a long run.
  `_post_log_chunk` takes the `session`, `auth` and resolved `directory` to use.

- `_execute_command` no longer loses output that a process flushes as it exits. EOF was
  declared when a read returned no bytes and `process.poll()` then reported the exit, so
  a process that flushed its last bytes and exited inside that window had them left
  unread. Under CPU load a 15-line apply reached the terminal as 0 bytes in 12 of 60
  runs. The returned output is re-read from the temp file and was always complete, so
  the loss was confined to the terminal and the streamed chunks. `poll()` is now sampled
  before the read: an empty read after an observed exit is a real end of file, because
  everything the process wrote is already on disk by then. Present since `90b6177`
  (0.11.7) and independent of log-chunk streaming.

## \[0.11.8\] - 2026-09-03

### Fixed

- `apply_automatically: False` now covers child directories that have no `.tf_wrapper`
  of their own. The flag was only ever read from a directory's own `.tf_wrapper`, so a
  parent that disabled automatic applies for a subtree was silently ignored: every child
  without its own wrapper fell through to the `is_config_directory` branch and was queued
  for apply. `walk_and_graph_directory` and `walk_without_graph_directory` now resolve the
  flag through the ancestor chain via the new `resolve_apply_automatically`, before the
  has-its-own-`.tf_wrapper` branch. Only this one flag is resolved hierarchically —
  `depends_on` and `config` stay per-directory, since `depends_on` inheritance is handled
  separately in `graph_wrapper_dependencies` with closest-ancestor-wins semantics.
  A child can still opt back in with an explicit `apply_automatically: True`.
  Affects `graph_apply` and `tf_apply` only; a manual `tf <dir> apply` never consulted
  the flag and is unchanged.

  Note for consumers: a config directory nested under one that sets
  `apply_automatically: False` stops being applied automatically once this version is
  picked up, even if it has its own `.tf_wrapper` — unless that `.tf_wrapper` sets
  `apply_automatically: True`. Audit such directories before upgrading.

## \[0.11.7\] - 2026-09-03

### Added

- Stream `terraform apply` output to the audit API as log chunks in real time,
  enabling the tfaudit frontend to poll and display live apply output.
  Chunks are flushed every 10 lines or 5 seconds (whichever comes first) via
  a new `POST /log_chunk` IAM-authenticated endpoint on `audit_api_url`. Chunks
  are posted to every URL in `audit_api_url`, matching the multi-URL behavior
  added in `0.11.4`.

## \[0.11.6\] - 2026-08-31

### Fixed

- A directory listed in another directory's `depends_on` no longer needs its own
  `.tf_wrapper` (or a `depends_on` key in it) to avoid crashing `graph_apply`/`graph_wrapper`
  dependency-graph construction with `Cannot list a dependency without tf_wrapper dependency configuration` / `sys.exit(1)`. A dependency target with no `.tf_wrapper`, or one that
  doesn't declare `depends_on`, is now treated as a leaf with no further dependencies of its
  own — the directory declaring the dependency carries that responsibility, not the target.
  `walk_and_graph_directory` also no longer double-schedules such a target: previously it
  could land in both the ordered dependency graph and the unordered post-graph batch, causing
  it to apply twice.
- A `depends_on` entry pointing at a directory with no Terraform config (no `.tf` files) is
  now excluded from the graph as a node, with a printed message naming it, instead of silently
  entering the graph and having `terraform init`/`apply` run against it. Its own `depends_on`
  entries, if any, are still resolved and wired directly onto the original dependent, so a
  chain running through such a pass-through target keeps its ordering guarantee instead of
  losing it.

### Changed

- A `depends_on` entry pointing at a target with `apply_automatically: false` is now a hard
  failure — `graph_wrapper_dependencies` raises `ManualDependencyError` — instead of either
  auto-applying the manually-managed target (the old bug) or silently excluding it from the
  graph. Excluding it can't actually preserve the dependent's ordering guarantee — a no-op
  placeholder wouldn't gate anything either, since `ApplyGraph._can_be_applied` treats a
  no-op predecessor as already satisfied — so there's no way to honor the dependency short of
  stopping and making the author resolve it explicitly: either drop the dependency, or set
  `apply_automatically: true` on the target. `graph_apply` and `visualize` catch the error and
  print it to stderr with exit code 1, rather than a bare `sys.exit(1)` deep inside a `utils/`
  helper (which `visualize` had no handler for at all) or leaking the message onto stdout.

## \[0.11.5\] - 2026-08-27

### Fixed

- Terraform output streamed through `tf` (e.g. the box-drawing characters in its
  error-lock formatting) no longer gets mangled into `U+FFFD` replacement
  characters. `_execute_command` decoded each raw byte independently, which
  broke multi-byte UTF-8 sequences apart; it now feeds bytes through an
  incremental UTF-8 decoder that reassembles full characters while still
  flushing output immediately (not line-buffered), so interactive terraform
  prompts still display without delay.
- `tf <path> console` no longer swallows typed input. `console` was routed
  through the same stdout-capture-to-file path as every other command, but
  terraform's own line editor only echoes keystrokes when it detects stdout is
  a real terminal. `console` now execs terraform directly with inherited
  stdio. Audit posting is already gated to apply/destroy so this doesn't
  change that, but it does deliberately give up terrawrap's stale-lock/
  digest-mismatch auto-recovery and network-error retry for `console`
  specifically, in exchange for a working terminal; a stale lock now surfaces
  terraform's raw error instead of being auto-unlocked, recoverable via
  `terraform force-unlock <lock-id>` in that directory.

## \[0.11.4\] - 2026-07-23

### Added

- `audit_api_url` in `.tf_wrapper` now also accepts a list of URLs. Each apply/destroy
  posts its audit info (initial "in progress" and the final status update) to every URL
  in the list; a failure posting to one URL is logged and does not block the others.
  A scalar value keeps the existing single-URL behavior. This lets an environment
  report applies to more than one terraform-audit-api instance (e.g. devops-testing
  applies feeding both the devops-testing and devops audit APIs).

## \[0.11.3\] - 2026-07-21

### Changed

- Ported the `0.10.22`–`0.10.29` changes from `main` onto the `0.11.x` line (which
  pins `python-hcl2~=8.1`): the multi-path SSM envvar support and `tf_validate` CLI,
  the SigV4 `aws_host` derivation, the `504 Gateway Timeout` retry, the ruff
  migration, the `mypy`/type-stub dependency cleanup, the `plan_check`
  `--no-version-check` flow, and the `convert_plan_to_json` retry. All Terraform-file
  parsing continues to route through the `terrawrap.utils.hcl` v8-compat wrappers.
  See the `0.10.22`–`0.10.29` entries below for details.

## \[0.11.2\] - 2026-05-27

### Changed

- Ported the `0.10.18`–`0.10.21` changes from `main` onto the `0.11.x` line: the
  duplicate-`tfaudit`-records fix in the `GraphEntry` apply path, the `plan_check`
  default-overridden `auto.tfvars` dependency fix, the multi-path SSM envvar support
  and `tf_validate` CLI, and the SigV4 `aws_host` derivation. (PR #222)

## \[0.11.1\] - 2026-05-14

### Fixed

- Suppress the release-candidate upgrade notice when a newer stable release already
  exists. When PyPI carried both `0.11.0` and `0.11.0rc2`, users on `0.10.x` and
  `0.11.x` were nudged to opt into the RC even though its final release had already
  shipped; the notice now surfaces only when `latest_rc > latest_stable`. (PR #218)

## \[0.11.0\] - 2026-05-05

### Changed

- Upgraded `python-hcl2` from `>=3,<4` to `~=8.1`. python-hcl2 v8 preserves quotes in
  serialized strings and adds metadata markers, so all Terraform-file parsing now routes
  through the new `terrawrap.utils.hcl` wrappers (`hcl2_load`/`hcl2_loads`), which apply
  `SerializationOptions(strip_string_quotes=True, explicit_blocks=False, with_comments=False)`
  to restore v7-style output. Callers in `config`, `config_mover`, `module`, and
  `tf_variables` were migrated to the wrappers so the rest of the codebase keeps working
  with plain dicts and unquoted string values. (PR #215)

## \[0.10.29\] - 2026-07-20

### Fixed

- `convert_plan_to_json` retries `terraform show -json` once when the first attempt exits 0
  but still produces no JSON. Observed intermittently in amplify-education/terraform-config
  CI under `--parallel-jobs=16`, hitting a different directory on different runs each time
  (never the same directory twice) — a same-input retry reliably clears it. Any non-zero
  exit is still a hard failure and is never retried. `extract_show_json`'s error message
  now also names the exit code and explicitly flags a genuinely empty capture, instead of
  surfacing only whatever noise (e.g. the version-staleness banner below) happened to
  precede the missing JSON.
- `plan_check`'s nested `tf` subprocess calls (init, plan, and the show-to-JSON conversion)
  now pass the new `tf --no-version-check` flag. Each of these calls previously re-ran its
  own PyPI staleness check and printed a "Terrawrap is stale" banner to stderr, which
  `execute_command`'s `capture_stderr=True` merges into the captured stdout — polluting
  (and, in the failure above, dominating) the diagnostic output for real terraform errors.

### Added

- `tf --no-version-check`: skips the per-invocation PyPI staleness check. Intended for
  callers like `plan_check` that invoke `tf` many times per run and already perform their
  own check once at the top level.

## \[0.10.28\] - 2026-07-18

### Changed

- Removed the vestigial `mypy` pin and moved `types-*` packages from `test-requirements.txt`
  into the `mirrors-mypy` hook's `additional_dependencies`, where the pinned mypy the hook
  actually runs can see them.

## \[0.10.26\] - 2026-07-16

### Changed

- Replaced pylint, isort, and black with `ruff` (lint + format) in pre-commit. Reformatting to
  ruff's 110-column line length reflowed docstrings, print strings, and CLI usage text across
  `terrawrap/`, `test/`, and `bin/`; behavior is unchanged. (AT-14951)

## \[0.10.25\] - 2026-06-17

### Fixed

- `version_check` exception handler now emits its warning to `stderr` instead of
  `stdout`. When the PyPI version lookup fails (network timeout, unreachable host),
  the bare `print()` was writing to stdout and could corrupt the output of
  subsequent `terraform show -json` calls, producing `no JSON object found` parse
  failures in the plan-check pipeline. (PR #230)

## \[0.10.24\] - 2026-06-09

### Fixed

- `plan_check --modified-only` now runs a plan for a directory whose only change
  is a file deletion. A deleted file is absent from the filesystem-derived
  dependency graph, so the changed path was silently skipped and the directory
  was never planned. It now falls back to the deleted file's parent directory,
  still gated by `should_run_plan_for` (a directory removed entirely stays
  excluded). (PR #229)

## \[0.10.23\] - 2026-06-08

### Fixed

- `tf` now retries commands that fail with `504 Gateway Timeout`, alongside the
  existing retryable conditions. (PR #228)

## \[0.10.22\] - 2026-05-26

### Added

- `.tf_wrapper` SSM envvars now accept `path` as either a string (existing) or a
  list of strings, plus a new `paths` alias that takes a list. When a list is
  provided, each path is tried in order. A path that raises
  `AccessDeniedException` or `ParameterNotFound` is silently skipped; other
  errors propagate. If every path is skipped, terrawrap exits with an error
  message listing the attempted paths and the caller's IAM identity (from
  `sts:GetCallerIdentity`).
- `tf_validate` CLI: schema-checks every `.tf_wrapper` under a given path. The
  `--fix` flag also prunes dead `depends_on` entries and back-fills
  `depends_on: []` on referenced targets — replacing the legacy
  `scripts/check_tf_wrapper.sh` in `terraform-config`. Uses `ruamel.yaml` so
  YAML comments survive a round-trip. Exits 1 when `--fix` rewrites files so
  CI dirty-tree checks fire.

### Changed

- SSM envvar resolution no longer uses `ssm-cache`; replaced with a small
  in-tree resolver that uses `boto3` directly. This lets terrawrap distinguish
  `AccessDeniedException` from `ParameterNotFound`, which `ssm-cache`
  collapses into a single `InvalidParameterError`.
- The new in-tree SSM resolver caches values for the lifetime of the process
  (no TTL eviction), where the previous `ssm-cache` library used a 10-minute
  `max_age`. Long-running terrawrap consumers should restart the process to
  pick up rotated SSM values; one-shot CLI invocations are unaffected.
- `SSMEnvVarConfig.path` is now a read-only property aliasing `paths[0]` for
  backward compatibility; new code should read `.paths` for the full list.
- Wrapper-config merging now treats the SSM `path`/`paths` fields with
  child-wins replacement semantics, not list-extension. The previous behavior
  would crash if parent and child declared `path` with mismatched types, and
  would silently union path lists across the inheritance chain.

### Removed

- `ssm-cache` is no longer a dependency.
- `SSM_ENVVAR_CACHE` module global in `terrawrap.utils.config` is removed.

## \[0.10.21\] - 2026-05-26

### Fixed

- `tf audit` now derives the SigV4 signing host (`aws_host`) from `audit_api_url`
  instead of a hard-coded value, so audit requests sign correctly when the audit
  endpoint differs per environment. (PR #224)

## \[0.10.20\] - 2026-05-18

### Fixed

- `plan_check` now detects directories whose `auto.tfvars` default value is
  overridden upstream (PR #219). Missing dependency edge previously caused
  `plan` to be skipped on affected dirs.

## \[0.10.19\] - 2026-05-14

### Fixed

- Stop double-recording `tf audit` records from the `GraphEntry` apply path.
  `GraphEntry.execute()` no longer forwards `audit_api_url` to the inner
  `execute_command()` call — `bin/tf` already reports apply/destroy to the
  audit API, so reporting at the outer level produced two rows per apply
  (~50% of all `tfaudit` rows). (AT-14812, PR #216)

## \[0.10.18\] - 2026-05-14

### Changed

- Suppress the RC upgrade prompt when the latest stable already matches or
  exceeds the latest RC on PyPI — users on 0.10.x and 0.11.x were being
  nudged into 0.11.0rc2 after 0.11.0 had shipped. RC notice now only fires
  when `latest_rc > latest_stable`. (PR #217)
- Rename the CI `rc/` branch pattern in `test-build-publish.yml` to the more
  general `release/`, supporting long-lived release branches. (PR #214)

## \[0.10.17\] - 2026-05-04

### Fixed

- `convert_plan_to_json` now tolerates stderr lines interleaved with the
  `tf show -json` stdout. Previously it stripped exactly one prefix line
  (`stdout[1:]`) on the assumption that only the wrapper's command echo
  preceded the JSON; because `_execute_command` runs with
  `capture_stderr=True`, terraform stderr (lockfile warnings, deprecation
  notices, etc.) was being merged into stdout and corrupting `tfplan.json`.
  (PR #213)

## \[0.10.16\] - 2026-05-01

### Fixed

- Compress terraform output larger than 5 MB (gzip + base64) into an
  `output_compressed` field before posting to the audit API. Snowflake apply
  output (~12.7 MB) was silently failing API Gateway with HTTP 413 because
  the response was never checked. Also adds `raise_for_status()` so future
  oversized payloads surface as errors instead of false successes. (PR #212)

## \[0.10.15\] - 2026-03-11

### Changed

- Update RC install prompt wording and fix `test-build-publish.yml`. (PR #208)

## \[0.10.14\] - 2026-03-10

### Changed

- Make `version_check` and the publish job RC-aware. (PR #205)

## \[0.10.13\] - 2026-02-24

### Changed

- Upgrade `packaging` to v26. (PR #204)

## \[0.10.12\] - 2026-02-20

### Changed

- Upgrade `packaging` to v24. (PR #203)

## \[0.10.11\] - 2026-01-30

### Changed

- Upgrade `mypy` version. (PR #201)

## \[0.10.9\] - 2026-01-05

### Added

- Pass `audit_api_url` through to `graph_entry`. (PR #200)

## \[0.10.8\] - 2025-07-23

### Fixed

- Surface and handle errors raised by `_post_audit_info` instead of letting
  them break the apply path. (AT-13689, PR #198)

## \[0.10.7\] - 2025-03-20

### Added

- `use_lockfile` support in `.tf_wrapper`. (AT-13020, PR #197)

## \[0.10.6\] - 2025-03-17

### Changed

- `tf_move` no longer attempts to move files that are untracked by git. (PR #196)

## \[0.10.5\] - 2025-03-17

### Changed

- `tf_move` no longer deletes the original state file in S3. (PR #195)

## \[0.10.4\] - 2025-03-17

### Added

- `tf_move` CLI for relocating terraform state between directories.
  (AT-12986, PR #194)

## \[0.10.3\] - 2024-11-04

### Added

- Support newer Python versions. (PR #192)

## \[0.10.2\] - 2024-08-30

### Changed

- Always pass `-upgrade` on `init`. (PR #191)

## \[0.10.1\] - 2024-08-30

### Changed

- Ignore extra-args handling when running `--help`. (PR #190)

## \[0.10.0\] - 2024-05-31

### Changed

- Update Python version and packages. (PR #188)

## \[0.9.35\] - 2024-03-06

### Changed

- Update `MANIFEST.in`. (PR #186)

## \[0.9.34\] - 2024-03-04

### Changed

- Rename the Python dependency file to the standard `requirements.txt`.
  (AT-10041, PR #180)

## \[0.9.33\] - 2024-01-16

### Fixed

- Match additional state-push error strings during retry. (PR #176)

## \[0.9.32\] - 2024-01-14

### Fixed

- Add support for re-pushing state when the original push fails. (PR #175)

## \[0.9.31\] - 2023-10-23

### Fixed

- Fix `GIT_REPO_REGEX` and `calc_repo_path` in `utils/path.py`. (PR #172)

## \[0.9.30\] - 2023-10-04

### Changed

- Default to ignoring Terraform lock files. (AT-10360, PR #169)

## \[0.9.29\] - 2023-09-29

### Changed

- Bump a number of dependencies. (PR #168)

## \[0.9.28\] - 2023-09-29

### Changed

- Stop deleting Terraform provider lock files automatically. (AT-10360, PR #167)

## \[0.9.27\] - 2023-09-01

### Fixed

- Catch an additional retriable error in the retry loop. (PR #166)

## \[0.9.26\] - 2023-08-31

### Changed

- Upgrade `PyYAML`. (PR #165)

## \[0.9.25\] - 2023-04-28

### Added

- TF Audit support for `tf destroy` applies. (AT-9247, PR #163)

## \[0.9.24\] - 2023-04-27

### Changed

- Apply `python-black` formatting and add the pre-commit check. (AT-9375, PR #164)

## \[0.9.23\] - 2023-03-24

### Fixed

- Extend the lock-create-time regex to handle microsecond precision. (PR #162)

## \[0.9.22\] - 2023-03-16

### Fixed

- Make the lock-create-time regex resilient to additional format variations.
  (PR #161)

## \[0.9.21\] - 2023-01-17

### Removed

- Remove duplicate TF Audit calls from `graph_entry`; the inner `bin/tf`
  invocation already records the apply. (AT-7866, PR #160)

## \[0.9.20\] - 2022-09-23

### Changed

- Change `--modified-only` behavior of `plan_check` command. `--modified-only` will now compare with `merge-base`
  using `git merge-base` command instead of directly comparing against the master branch

## \[0.9.19\] - 2022-09-21

### Changed

- Bump required version for jsons package because the old failed with python >= 3.8

## \[0.8.8\] - 2021-04-20

### Changed

- Fix parsing of the wrap file config

## \[0.8.7\] - 2021-03-31

### Changed

- Add parallel jobs option to the `plan_check`

## \[0.8.6\] - 2021-03-29

### Changed

- Improvements to `backend_check`

## \[0.8.5\] - 2021-03-29

### Changed

- Update `jsons` package to version `>=1.0.0,<1.3.0`

## \[0.8.4\] - 2021-03-26

### Changed

- Updated plan check to ignore git directory

## \[0.8.3\] - 2021-02-23

### Changed

- Update `PyYAML` package to version >=5.3.1,\<6

## \[0.8.2\] - 2021-02-19

### Changed

- Check that a path is a directory before attempting to run `plan` when running `plan_check`

## \[0.8.1\] - 2021-02-16

### Changed

- Terraform provider version lock files are not automatically deleted

## \[0.8.0\] - 2021-02-11

### Changed

- Refactored `plan_check` when using `--modified-only` to build a graph when scanning for directories that
  were changed or affected by a change (such as symlinks, module changes, auto.tfvars, etc). This fixes a
  number of edge cases where `plan_check` missed directories that should have had `plan` run.

## \[0.7.0\] - 2021-01-29

### Changed

- Fixed a bug in `graph_apply` when there are symlinks to directories above the directory being applied

## \[0.6.15\] - 2020-12-15

### Changed

- update `jsons` package to version >=1.0.0,\<1.2.0

## \[0.6.14\] - 2020-12-15

### Changed

- revert `jsons` package to version 0.10.2

## \[0.6.13\] - 2020-12-15

### Changed

- update `jsons` package to version 1.3.0

## \[0.6.12\] - 2020-12-10

### Changed

- Add `tf_wrapper` config check for the `connect_symlinks` in `graph_apply`

## \[0.6.11\] - 2020-11-02

### Changed

- Bump `python-hcl2` version

## \[0.6.10\] - 2020-10-30

### Changed

- Fix report error on parsing module

## \[0.6.9\] - 2020-10-28

### Changed

- Update plan_check to print IAM and error directories

## \[0.6.8\] - 2020-10-10

### Changed

- Fix retry another throttle error

## \[0.6.7\] - 2020-7-9

### Changed

- Catch no cycle error for visualize

## \[0.6.6\] - 2020-06-11

### Changed

- Make downloaded plugins executable

## \[0.6.5\] - 2020-06-11

### Changed

- Create plugin directory if it doesn't exist before downloading plugins

## \[0.6.4\] - 2020-06-09

### Changed

- Fix error handling in graph apply

## \[0.6.3\] - 2020-06-09

### Changed

- Fix bug when parsing S3 URLs while downloading plugins

## \[0.6.2\] - 2020-06-08

### Added

- Added support for downloading plugins from platform specific URLs.
  For example on Mac, Terrawrap will try downloading from `<plugin_url>/Darwin/x86_64` first and fallback to
  downloading from `<plugin url>`. See README for more details.

- Added support for downloading from plugins from S3 using the AWS SDK

## \[0.6.1\] - 2020-06-08

### Changed

- Changed `backend_check` to ignore directories that don't contain `.tf` files

## \[0.6.0\] - 2020-06-05

### Added

- Added support for a new `plugins` config option in `.tf_wrapper` to automatically download third party
  plugins when running `init`. See the README for info.
