# State: `stint.state`

The on-disk state file (`alias → id` maps + current revision) and the snapshot types written by reflection. State files contain no secrets but do identify your tenant — keep them out of git (private storage; a built-in state backend is planned).

::: stint.state
