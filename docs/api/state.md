# State: `stint.state`

The on-disk state file (`alias → id` maps + current revision) and the snapshot types written by reflection. State files contain no secrets but do identify your tenant — keep them out of git (private storage; a built-in state backend is planned). Applies take a local `<state>.lock` that records hostname and PID; see [State and locking](../guides/state-and-locking.md).

::: stint.state
