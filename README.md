# skill-pi-config-sync

Pi skill for reviewing and synchronizing the approved Pi configuration files through WebDAV.

The workflow is plan-first: it generates a redacted plan plus a fine-grained, per-block diff view (JSON paths, markdown hunks, whole-file units), requires explicit confirmation before applying changes, verifies local SHA256 and remote WebDAV ETags, and creates local backups before writes.

Fixed exclusions:

- `EXCLUDED_JSON_KEYS`: `auth.json` → `kimi*` entries (existing top-level key exclusion).
- `EXCLUDED_PACKAGES`: `settings.json` → `packages` → `npm:@companion-ai/feynman`. Matches a string source or an object's `source`, including a nonempty `@version`, tag, or range suffix. Matching is exact and case-sensitive by npm identity, not a name prefix, git/local path, or object's `name`.

Excluded package entries and their complete configuration never participate in semantic comparison, diff values, or resolution units. `local`, `remote`, and `union` synchronize only ordinary packages, preserving each destination's own excluded entries; `skip` keeps both originals. No excluded entry is transferred from the other side or removed. Whole-file WebDAV writes may reserialize a destination's existing excluded entries without changing their values. Their relative order is preserved; absolute positions can shift when ordinary package counts change.

Missing `packages`, an empty array, and an excluded-only array compare as the same empty ordinary-package collection. A resolution can materialize `packages: []`. Ordinary package equality/union still uses full JSON values, not npm identity deduplication. Even when `settings.json` is absent on one side, only its five allowed fields are synchronized, never a whole-file copy that could import excluded packages or private settings. Replacing an array with a non-array is rejected if it would lose excluded entries.

Plans contain no configuration values. Full-file SHA256/ETag concurrency checks remain intact: changing even an excluded entry invalidates an existing plan. Regenerate plans after this script update.

Offline tests (no credentials or network required):

```bash
python -m unittest discover -s tests -v
```

See [`SKILL.md`](SKILL.md) for usage and scope.
