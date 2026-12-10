# Security / time-tracking shape research (GH #80, live-verified 2026-12-10)

Probes on the verify tenant (REST reads/writes on the scratch issue;
timetracking cleared back to original, security was unset and left
unset, screen membership reverted). No automation rules, nothing billed.

## Verdicts

1. **timetracking**: write `{"originalEstimate": "30m"}` accepted. Read
   back: derived object (`originalEstimate`, `remainingEstimate`, and
   `*Seconds`) and the `timeoriginalestimate` field becomes seconds
   (int, 1800). Clearing: `{}` accepted (back to `{}` / None).
2. **security**: read None or object. Writes rejected with
   `Field 'security' cannot be set. It is not on the appropriate screen,
   or unknown` — BOTH by `{"name": "Public"}` and `{"id": "10000"}"`,
   EVEN after adding `security` to the edit screen (screen 10159) and
   waiting 10s for propagation. The project HAS an issue security level
   scheme (`GET /project/SEC/issuesecuritylevelscheme` -> Internal /
   Public / Reporter Only). So writability depends on something beyond
   screen membership on this tenant: the field configuration, the Set
   Issue Security permission, or a Cloud plan restriction. Shape verdict
   is NOT obtainable here; do not guess a shape for the typed path.
3. **sprint / epic link**: greenhopper plugin fields
   (`com.pyxis.greenhopper.jira:gh-sprint`, `gh-epic-link`) with
   per-tenant customfield ids — they surface through reflect/state as
   custom fields, not system fields. Not probed further this round.

## Design inputs

- timetracking is writable and shape-verified: a typed surface is cheap
  (attr -> {"timetracking": {"originalEstimate": ..., "remainingEstimate":
  ...}}; read gives seconds ints).
- security is NOT verifiable on this tenant and its value space is
  project-scoped (name -> level id resolution would need state, like
  select options). Typing it now would ship an unverifiable shape.
- sprint/epic are custom fields from stint's perspective already; typing
  them means a new _FieldType family, or a generic escape-hatch field
  class for plugin types.
