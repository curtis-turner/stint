# State and locking

Each environment has a state file (`state/<env>.yaml`) that maps schema
aliases to Jira object IDs and records the current migration revision.
The file holds no credentials or tokens. It does carry the tenant URL and
those ID mappings, so keep it out of a shared or public repository. Store
it in private storage — a private repo, a shared drive, a CI artifact —
at the same path wherever applies run. Secrets stay in `STINT_USER` and
`STINT_TOKEN`.

`stint stamp` rebuilds the alias → id maps from the live tenant. The
revision pointer is the one value stamp cannot derive; set it with
`stamp --revision <rev>`.

A save that would write the same bytes already on disk leaves the file
untouched. `upgrade`, `downgrade`, `stamp`, and `apply` still check that
the state path is writable once before they talk to Jira.

## Local lock

`stint upgrade`, `stint downgrade`, `stint stamp`, and `stint apply` take
an advisory `<state>.lock` on the local filesystem before they read or
write state. The lock file records the holder's hostname, PID, acquire
time, and an ownership token.

If a later command finds that lock and the recorded hostname is this
machine (or the lock is a legacy file with no hostname) and the PID is
no longer running, stint treats the lock as stale and reclaims it. A lock
whose hostname is another machine is left in place: this process cannot
tell whether that PID is still alive.

When a lock still looks live and you know the holder is gone, pass
`--force-unlock` on the command that needs the state file:

```console
$ stint upgrade --env prod --force-unlock
```

`--force-unlock` removes the existing lock and then acquires a new one.
Use it only when no other apply is running against that state file.

The lock serializes processes on one machine. It does not coordinate
teammates or CI runners on different machines. Two applies against the
same tenant at once can double-apply ops (Jira admin REST has no
transactions) and diverge the state file.

## Optional tenant lock

`upgrade`, `downgrade`, `stamp`, and `apply` accept `--tenant-lock`. When
that flag is set, stint also writes an advisory marker into Jira: the
entity property `stint.apply.lock` on the lowest-id global issue type.
Every Cloud tenant already has those issue types, so the lock works
before the first project exists. The account needs Administer Jira, the
same permission the configuration plane already requires.

Acquire reads the property, writes a record with hostname, PID, acquire
time, and a unique token, then reads it back. If another writer won the
race, the command stops. Release deletes the property only when the token
still matches. `--force-unlock` also clears a stuck tenant lock.

The tenant lock is opt-in and advisory. Jira entity-property writes are
last-write-wins, not compare-and-swap. A crashed holder leaves the
property in place: this process cannot probe a PID on another machine.
Pass `--force-unlock --tenant-lock` when you know no other apply is
running.

```console
$ stint upgrade --env prod --tenant-lock
```

## Multi-writer pattern: CI on main

The supported way to share a tenant across people is to apply from CI on
`main`. Pipeline concurrency serializes those applies, and the state file
is injected into the runner from private storage rather than committed
to the application repository. Developers run `stint revision` and
`stint check` locally; `stint upgrade` against a shared environment runs
in that pipeline.

`--tenant-lock` is the optional extra when applies can start from more
than one machine and CI concurrency is not the serializer.
