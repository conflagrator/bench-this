# Setup contract

Use this checklist after scaffolding and before validating tasks. The benchmark image serves two
independent purposes: it provides the target project's build/test environment and the selected
coding-agent harness. Preserve both.

## Docker image

- Extend the scaffold Dockerfile with the project's runtimes, native libraries, and build tools. Do
  not replace the base image without carrying forward the selected harness CLI and its pinned
  version.
- Install harnesses and project setup tools in system paths such as `/usr/local/bin`. The runner
  uses the host user's numeric UID/GID (see the Windows note below) and a temporary `HOME`;
  executables must not resolve through `/root`, a login shell profile, or another user's home
  directory.
- Match the base image to the runtime the project requires **at the task commits** — read `engines`,
  `.nvmrc`, `.node-version`, `.tool-versions`, or the language equivalent. The scaffold's tag is a
  placeholder, not a default that suits every project.
- Do not reinstall a package manager the base image already provides. Official `node` images ship
  npm, yarn 1.x, and corepack, so `npm install --global yarn` fails with an `EEXIST` error on
  `/usr/local/bin/yarn`. Assert the expected version instead, as the scaffold Dockerfile shows.
- Prefer real system-wide installations over symlinks into a root-owned installer directory. If an
  installer writes into a home directory, copy the executable into a world-executable system path
  and verify the final resolved target.
- Pin runtime and harness versions. Respect the historical project's runtime constraints rather than
  whichever interpreter a host-side environment manager happens to select.
- Keep credentials and provider configuration out of the image.

## Project setup

`setup.sh` receives a workspace as `$1`. It runs inside the image with network access, a temporary
home, all Linux capabilities dropped, and privilege escalation disabled. Validation runs it once for
each historical workspace. A measured cell runs it once before solving, then copies the candidate
into a separate evaluator workspace and runs it there again. The second setup prevents solver
changes to `.venv`, `node_modules`, or similar dependency environments from affecting evaluation.

- Make setup non-interactive and deterministic from the checked-out lockfiles or manifests.
- Install only project dependencies and generated build artifacts. Do not add credentials, hidden
  tests, benchmark metadata, or host-specific paths.
- Use commands available inside the image. Do not rely on host aliases, shell startup files, or
  host-managed virtual environments.
- Avoid `chmod` on a file that came from the repository. Bind-mounted host files are already `0777`,
  so it is rarely needed, and on Docker Desktop they are owned by a UID the container may not be.
  The runner handles the common case (see the Windows section below), so do not work around it by
  rewriting product source to change its ownership: that mutates the tree being measured.
- Ensure setup works at every task's base and reference commit; dependency metadata can differ
  across history.
- Prepare enough of the real project environment for a solver to run the repository's normal
  task-relevant checks. A setup that supports only the hidden evaluator is incomplete. Verify the
  project package manager, focused tests, typechecker, or build command named in the task-agent
  report actually resolves inside a staged solver workspace at both commits.

Set `defaults.setup_timeout_seconds` independently from `evaluator_timeout_seconds`. Both must be
positive integers. An older v1 manifest without a setup timeout falls back to its evaluator timeout.
Keep `solver_timeout_seconds: null` unless the user explicitly requests a finite experimental
budget. Do not shrink task scope or reject a candidate merely to fit an arbitrary solver deadline.

Install evaluator runtime dependencies here, not from `hidden-tests/run.sh`. Public and hidden
evaluators reuse the separately prepared evaluator workspace without network access.

Hidden evaluator files are mounted read-only at `/evaluator`. Never copy them into the exported
workspace, even temporarily. Run files from that path, but direct caches, temporary files, and
generated output elsewhere (or disable them). If imports require a project-relative layout, recreate
it under an evaluator-private temporary directory and link or reference only the needed product
files from the workspace.

The required canonical public tests are mounted read-only at `/public-tests` during evaluation. The
solver receives a writable copy at `.agent-bench-public-tests/` so it can inspect and run the
tests, but evaluation never trusts that copy. The runner reports final modifications or deletions of
supplied public test files as integrity telemetry without changing the score. Public evaluators have
the same no-network, no-credential, bounded-runtime constraints as hidden evaluators.

## Windows and Docker Desktop hosts

Docker Desktop's bind mounts do not behave like a native Linux mount, in two ways that change what
`setup.sh` and the Dockerfile may assume.

**Host files are presented as `uid 0 gid 0 mode 0777`.** They are readable, writable, and deletable
by any container user, but POSIX `chmod` requires the caller to own the file or hold `CAP_FOWNER`,
so a container running as an ordinary non-root UID cannot change their mode. This aborts ordinary
installs: yarn's `linkBin` does `symlink(src, dest)` then `chmod(dest, '755')`, and `chmod` follows
the link onto the repository file it points at, producing

```
error Error: EPERM: operation not permitted, chmod '/workspace/<pkg>/node_modules/.bin/<tool>'
```

The runner handles this by running as the UID that already owns the mount on Windows hosts
(`docker.container_user`). That grants no capabilities — measured side by side, `--cap-drop=ALL`
with either UID leaves `CapEff 0000000000000000` and `NoNewPrivs 1`, and `mknod` and `mount` stay
refused — but it restores owner-based `chmod`, which took the same yarn workspace install from the
error above to a clean finish. `--cap-add=FOWNER` does *not* work here: Docker cannot place a
capability in a non-root UID's effective set, so it stays empty. POSIX hosts are unaffected and keep
using `os.getuid()`.

Two consequences worth knowing when writing `setup.sh` for a Windows host:

- Files the container creates inside the mount are owned by that UID with a default umask, so they
  are `0600`/`0700` rather than `0777`. Anything reading them later runs as the same user, but do
  not assume world-readable dependency trees.
- Ownership-preserving copies (`cp -a`, `tar -p`, `rsync -a`) warn "failed to preserve ownership"
  because `CAP_CHOWN` is dropped. The copy still completes; prefer `cp -R` where the exit code
  matters.

`run.py doctor` includes a `mount-permissions` check that writes a file to a bind mount and has the
container `chmod` it, so this is a named failure at setup time rather than a mystery twenty minutes
into an install. A setup failure whose output matches the refusal above is annotated with the same
explanation.

Do not work around this in `setup.sh` by re-owning the offending files. Rewriting a repository file
to change its ownership mutates the tree the benchmark is measuring, and it is no longer necessary:
the same yarn workspace install that failed with the EPERM above completes without any such step,
verified against the real project.

**Container-created links are opaque to the host.** A package manager linking workspace packages
(`node_modules/@scope/<pkg>` -> `../../<pkg>`) produces NTFS reparse points tagged `0xa000001d`,
which Windows does not present as symlinks: `os.path.islink()` is False, `lstat` reports a directory
with mode `0o40777`, and any attempt to open or traverse the entry fails with `[WinError 1920]`.
`shutil.rmtree` and `shutil.copytree` both walk into them and fail. The runner therefore deletes
workspaces with `rmdir /s /q` and copies the evaluator workspace inside the container; benchmark
authors need only know that host-side tooling pointed at an installed workspace will hit this.

**The bind mount, not the download, is what setup time is spent on.** Three installs of the same
lockfile in the same image, each changing one variable:

| variant                                                             | install   |
| ------------------------------------------------------------------- | --------- |
| bind-mounted workspace, cold package cache (the real configuration) | 3590 s    |
| **container-internal filesystem**, cold package cache               | **985 s** |
| bind-mounted workspace, warm package cache                          | 2853 s    |

Taking the workspace off the bind mount removes **72.6%** of the install; pre-populating the package
cache removes only **20.5%**. So baking a warm cache into the image — the obvious optimization —
buys comparatively little, and a project that cannot explain its setup cost should suspect
bind-mount I/O before its network. Nothing in `setup.sh` can move the workspace off the mount, since
that is the tree the solver edits; the lever is the runner's, and it is the same one described next.

**The same cost lands again on the evaluator workspace copy.** A measured cell copies the candidate
workspace into a separate evaluator workspace, and on a bind mount that copy is expensive out of
proportion to its size. Measured moving an identical subset of the 1.9 GB tree described above:

| copy strategy                             | rate        | projected for 237709 files |
| ----------------------------------------- | ----------- | -------------------------- |
| `cp -a`, bind mount to bind mount         | 29 files/s  | 138 min                    |
| `tar` stream, bind mount to bind mount    | 46 files/s  | 87 min                     |
| `cp -a`, bind mount to Docker volume      | 32 files/s  | 125 min                    |
| `tar` stream, bind mount to Docker volume | 115 files/s | 35 min                     |

The runner uses the `tar` stream. Note what the table says about the destination: moving it off the
bind mount alone buys almost nothing (1.1x), because the per-file cost is paid on the read side too;
it only pays off once `tar` has removed the per-file round trip, and then the two compose to 4x. If
you are measuring an install-heavy project on Windows and the evaluator setup phase dominates your
wall clock, putting the evaluator workspace on a Docker volume is the remaining lever, at the cost
of managing volume lifetimes.

## Verification order

Run the self-contained CLI directly from the target repository:

```bash
./benchmarks/run.py validate            # POSIX
python benchmarks/run.py validate       # any platform, required on Windows
./benchmarks/run.py build
./benchmarks/run.py validate-tasks --jobs <n>
```

Both forms are equivalent. On Windows the `#!/usr/bin/env python3` shebang is ignored, so
`./benchmarks/run.py` reaches the Python app-execution alias and fails; name the interpreter there.
Doing so is not a project environment manager, so it does not violate the rule below.

Do not prefix these commands with `uv run`, Poetry, npm, or another project environment manager.
Those wrappers can silently select a different host runtime even though the runner vendors its
Python dependencies.

As coordinator, you own task validation as part of benchmark creation; do not hand it off to the
user. Task agents report setup requirements but do not run these commands. Before starting
validation, inspect host and Docker CPU and memory when possible. A validation worker may run two
substantial setup environments, so consider disk, network, and memory pressure rather than host CPU
count alone.

### Concurrency and expected cost

Budget setup as the dominant cost, not the evaluators. Measured setup phases for one large
JavaScript monorepo (888 packages, 9 workspaces, producing a 237709-file 1.9 GB tree):

| host state                                               | setup phase |
| -------------------------------------------------------- | ----------- |
| idle overnight machine                                   | 1297-1503 s |
| ordinary working desktop (browser open, Defender active) | 1892-3147 s |

Validation runs setup **twice per task**, and each measured cell runs it again, so three tasks cost
six setups. That sweep took **5.1 hours** on the loaded machine against roughly 2.5 on the idle one.
Host load is not a second-order effect here: during that sweep, non-benchmark processes were using
69% of the machine's CPU, most of it in `dllhost` and Defender's scanner walking the files the
install wrote. Excluding the benchmark temp directory from real-time scanning is the single cheapest
improvement available on Windows.

Concurrency does not always recover the time. On a Windows bind mount, a `--jobs 3` sweep was still
inside the install's link phase at 2418 s per task — at least 1.9x the single-task cost — and hit
the timeout without finishing, while `--jobs 1` completed. Prefer `--jobs 1` for install-heavy
projects on a bind-mounted host, and reach for higher bounded values only when Docker can sustain
that many concurrent installs. Also use `--jobs 1` when reproducing contention or timeout failures.
Use the CLI default of three when inspection is unavailable and the project's install is light. The
runner caps workers at the task count, preserves base-before-reference ordering within each task,
and keeps task logs and receipts isolated.

Size `defaults.setup_timeout_seconds` against a **cold install through a bind mount on a machine you
are still using**, not a warm host measurement. The project above needed 5400 s to leave headroom
over a 3147 s worst case; a host-side install of the same lockfile takes minutes. The timeout has to
cover the slowest commit in the task set under the worst host load you expect.

Two costs do not appear in any phase duration and surprise people:

- **Discarding an installed workspace.** Deleting that 237709-file tree ran for minutes between
  phases, during which the run looks stalled and no container is present. The runner now records it
  as `workspace_cleanup` in `phase_durations`.
- **The evaluator workspace copy**, which a measured cell pays but validation does not. See below.

Do not parallelize separate `validate-task` shell calls. `validate-tasks` owns bounded concurrency
and prints task and phase progress while suppressing interleaved raw output. Complete per-phase logs
remain available for diagnosis. Use `validate-task <task-id> --verbose` for focused diagnosis and
task-local retries.

### Running validation longer than a shell timeout

Validation regularly runs for hours, which outlasts any agent shell-tool timeout — Claude Code's
Bash tool caps its `timeout` at 600000 ms (10 minutes). Do not wait on the call. Launch the runner
detached, then poll its receipts.

```powershell
# Windows
$out = "benchmarks/results/validation-sweep.out.log"
$err = "benchmarks/results/validation-sweep.err.log"
$p = Start-Process -FilePath 'python' `
     -ArgumentList 'benchmarks/run.py','validate-tasks','--jobs','1' `
     -WorkingDirectory '<repo>' -NoNewWindow -PassThru `
     -RedirectStandardOutput $out -RedirectStandardError $err
$p.Id
```

```bash
# POSIX
nohup ./benchmarks/run.py validate-tasks --jobs 1 \
  > benchmarks/results/validation-sweep.out.log \
  2> benchmarks/results/validation-sweep.err.log &
echo $!
```

Then poll on an interval, reading `benchmarks/results/validation/<task>/latest.json` and the phase
logs under the attempt directory. Per-phase `phase_durations` in the receipt distinguish "still
working in the install's link phase at 1350 s" from "timed out at 2418 s"; prefer them to raw log
tailing.

Identify the current sweep by its attempt directory, not by recency alone. `ls -t` also surfaces
abandoned attempts from earlier runs, and a stale `latest.json` from a previous sweep reads exactly
like a current result. Note the `attempt_id` the run prints, or record the start time and ignore
anything older.

### Reaping orphaned containers

`--rm` only removes a container after it terminates normally, so killing the CLI — including by
shell timeout — leaves its containers running. They keep holding CPU, memory, and the bind mount,
and then compete with the next sweep. After any interrupted run, before relaunching:

```bash
docker ps --filter name=agent-bench --format '{{.Names}}\t{{.CreatedAt}}'
docker ps --filter name=agent-bench -q | xargs -r docker rm -f
```

Every container the runner starts is named `agent-bench-<hex>`, so that filter finds all of them and
no separate registry file is needed. When another sweep is deliberately running, remove by name
using the creation timestamps rather than clearing the whole filter.

When setup fails, fix benchmark-owned `Dockerfile`, `setup.sh`, task files, or evaluators. Rebuild
after Dockerfile changes. Changes to the shared image or setup invalidate the common validation
environment, so rerun `validate-tasks` for every task. After task-local prompt, manifest, public, or
evaluator changes, run `validate-task <task-id>` sequentially for each affected task and never rerun
unaffected tasks. Never patch product source to make validation pass.

Only an exit-zero command plus a terminal `validated` receipt and inspected phase logs proves task
validation. Timeouts, partial or running receipts, and worker-local checks do not. Confirm the base
evaluator reached a behavioral assertion; missing files, imports, commands, dependencies, compile
errors, or uncaught initialization exceptions are infrastructure failures even if the test framework
returns 1. Full phase logs remain in the unique attempt directory; pass `--verbose` only when live
raw output is useful.

Only after every task validates should treatment setup begin. Provider, model, and auth profile are
user choices; do not derive them from existing credential folders, example configurations, or a
provider's error suggestions.
