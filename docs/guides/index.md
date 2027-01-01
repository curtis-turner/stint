# Guides

Practical walkthroughs for the two halves of stint. Read in order if you're new; otherwise jump in.

| Guide | Covers |
|---|---|
| [Quick start](quick-start.md) | End-to-end: declare → validate → migrate → apply → query |
| [Schema as code](schema.md) | Custom fields and field contexts, screens, schemes, issue types, projects, components, versions, priorities, resolutions, roles, security schemes, permission schemes, notification schemes, workflows, automation rules, validation |
| [Team-managed projects](team-managed.md) | Experimental TMP dialect, internal APIs, opt-in risk |
| [Migrations](migrations.md) | Revision graph, autogeneration, the `op` namespace, brownfield `stamp` |
| [State and locking](state-and-locking.md) | State file, local lock, optional tenant lock, `--force-unlock`, CI on `main` |
| [Querying and writing](querying.md) | Sync/async sessions, identity mapping, dirty tracking, JQL, partial commits |
| [CLI reference](cli.md) | Every command and the shared flags |

Everything here has a runnable companion in the repo's [`examples/`](https://github.com/curtis-turner/stint/tree/main/examples) directory — including the experimental team-managed walkthrough.
