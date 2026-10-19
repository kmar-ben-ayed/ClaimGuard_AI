# Database repair notes

This checklist records the two database issues to resolve. Neither requires deleting the database.

## Dataset split and evaluation

**Problem:** Bundled development and stress claims already exist in `app.claims` with `split = NULL`. Backfill skips existing claim IDs, so it does not assign their split. The database also has claim payloads that differ from the bundled versions. Evaluation selects claims by split and therefore cannot evaluate development yet.

**Observed in the current database:** 400 development claims and 50 stress claims have a null split; four development and three stress payloads differ from the bundled data. Validation claims are already assigned to `validation` and match the bundled payloads.

**Fix safely:**

1. Update backfill/repair logic to assign a split to an existing claim only when its stored `payload_hash` matches the bundled claim's hash.
2. Report payload mismatches and leave those claims unchanged until their contents are reviewed. Do not overwrite them or assign their split automatically.
3. After every labeled claim for a split has a matching stored claim, run evaluation, for example:

   ```powershell
   $env:PYTHONPATH = "src"
   python -m db.evaluation --split development
   ```

The current `python -m db.backfill` does not perform step 1, so rerunning it alone will not fix the split assignment.

## Audit actor ID, name, and role

**Problem:** For human events, the PostgreSQL writer stores the user UUID in both `audit.events.actor` and `audit.events.actor_user_id`, and leaves `actor_role` null. `app.users` has required `email`, `display_name`, and `role` fields.

**Fix for new events:** Change the audit writer to store the UUID in `actor_user_id`, a readable name or email in `actor`, and the user's role in `actor_role`. Keep `system` and `ai` as readable actor labels for non-user events; they have no user UUID.

**Existing events:** `audit.events` is append-only, and `actor` participates in the event hash chain. Directly changing old rows is blocked and would invalidate chain verification. Without deleting the database, the safe choices are:

- Resolve a human-readable actor name in the API/UI from the existing `actor_user_id` and `app.users`. This changes display only; stored audit rows remain unchanged.
- If historical role snapshots must be stored, design a controlled audit migration that preserves verifiability and accounts for existing anchors. Do not disable append-only protections or edit rows manually.

Fixing future audit writes does not require deleting the database. It will not retroactively fill the old `actor_role` column.
