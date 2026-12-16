# skill-pi-config-sync

Pi skill for reviewing and synchronizing the approved Pi configuration files through WebDAV.

The scope is seven fixed files plus the `prompts/` directory (synced recursively, union of both sides): `AGENTS.md`, `auth.json`, `models.json`, `settings.json`, `presets-plus/config.json`, `web-search.json`, `extensions/pi-openai-toolkit/config.json`, and every ordinary file discovered under `prompts/` on either side.

The workflow is plan-first: it generates a redacted plan plus a fine-grained, per-block diff view (JSON paths, markdown hunks, whole-file units, and one block per package for `settings.json` → `packages`), requires explicit confirmation before applying changes, verifies local SHA256 and remote WebDAV ETags, and creates local backups before writes. JSON diff blocks print the actual content of both sides (objects field by field, arrays item by item, wrapped onto multiple lines when long); when both sides are arrays the view also compares entries and lists `local-only` / `remote-only` items plus the shared count. Secrets are still masked with `len=` and SHA256 fingerprints. `prompts/` and whole-file units remain name/status only.

`prompts/` directory sync:

- `SYNC_DIRS = ("prompts",)`; discovery is recursive on both sides: a local directory walk (symlinks skipped) and WebDAV `PROPFIND` with `Depth: 1` (404 means an empty directory). Relative paths are POSIX-style, percent-decoded from the returned `href`s.
- The per-run file list is `FILES` in its original order followed by the sorted union of discovered `prompts/` paths; `load_plan` rejects unsorted, duplicated, or out-of-subtree dynamic paths.
- Path safety: `..`, empty segments, backslashes, control characters, and absolute paths are rejected (locally and for `href`s); a `href` outside the configured base URL, on another host, or outside the requested directory is an error, never silently skipped. Recursion is capped at 32 levels.
- Per-file semantics under `prompts/`: **name-only (existence) sync, content is never compared or shown**. Present on both sides = unchanged (no unit, each side keeps its own content); present on only one side = one whole-file unit with a copy suggestion (`update_remote`/`update_local`); apply copies the source side's bytes to the other side. Content changes between plan and apply do not invalidate the plan (only existence is re-checked; added/deleted/renamed files still abort apply).
- `apply` re-discovers both sides and refuses to write when the `prompts/` set differs from the plan on either side (added, deleted, or renamed files); for prompts paths only existence is re-validated, while the SHA256/ETag/per-file semantic checks still apply to the seven fixed files. The script never deletes files under `prompts/`.

Per-package blocks:

- `settings.json` → `packages` is diffed per package identity: a string entry is its own identity, an object entry uses its `source` field (exact, case-sensitive, no prefix/similar matching, `name` is ignored).
- Block ID: `settings.json:pkg:<package identity>`. Identical JSON on both sides produces no block; the same identity with different JSON, or an identity present on only one side, produces one block ("两端不同" / "仅本地有" / "仅云端有").
- ID escaping: only `A-Z a-z 0-9 - . _ ~ : / @ +` stay literal; every other character (space, `=`, `%`, `#`, `?`, `&`, `<`, `>`, `^`, quotes, backslash, control and non-ASCII characters) is written as `%XX` of its UTF-8 bytes (uppercase hex). The result is a single whitespace-free token, reversible, never equal to a `:json:` / `:text:` / `:file` ID, and free of `=` so `--resolve ID=choice` stays unambiguous.
- Package blocks never carry `auto` / `reason` / a prefilled decision: any choice installs or uninstalls software, so the user must decide per package. `--decisions-out` keeps `skip` for them, and an undecided package block blocks `apply`.
- Decisions per package: `local` = both sides take the local entry (absent locally means delete it from the remote), `remote` = both sides take the remote entry (absent remotely means delete it locally), `skip` = both sides keep their own. `union` is rejected for package blocks. A package that exists on only one side is never deleted or installed as a side effect of a decision about another package.
- The whole-array decision `settings.json:json:/packages=local|remote|union` is rejected with a message pointing to `settings.json:pkg:<package identity>`; it is only accepted when the plan falls back to the whole-array block.
- Order: each side keeps the relative order of its own entries; entries newly gained by a side are appended at the end (in the source side's array order).
- Fallback to the whole-array block (no suggestion, annotated in the view): duplicate identities on one side, entries without a determinable identity (not a string and no string `source`, or an empty string), a non-array `packages`, or an identity that looks like it embeds credentials (`scheme://user:pass@host`, kept out of the plan).
- Package identities appear in the plan, diff report and decision files because they are part of the block ID; all other configuration values stay out of the plan. `PLAN_VERSION` is now 8 (seven fixed files plus dynamic `prompts/` paths), so plans generated by an earlier script must be regenerated.

Fixed exclusions:

- `EXCLUDED_JSON_KEYS`: `auth.json` → `kimi*` entries (prefix match) and the exact key `openai` (written `=openai`; a `=` prefix means exact match, so `openai-codex` etc. are not covered).
- `EXCLUDED_MD_SECTIONS`: `AGENTS.md` → sections whose heading starts with `## Self-Improving` or `## Proactivity` (managed by the corresponding skills' setup). A section spans from its heading to the next `#`/`##` heading or EOF. Excluded sections are ignored entirely: no diff units, never transferred to the other side, never overwritten or deleted; each side keeps its own. Whole-file creation strips them; whole-file overwrite of a destination that has its own sections is rejected. The plan view lists excluded section prefixes (no content).
- `EXCLUDED_PACKAGES`: `settings.json` → `packages` → `npm:@companion-ai/feynman`. Matches a string source or an object's `source`, including a nonempty `@version`, tag, or range suffix. Matching is exact and case-sensitive by npm identity, not a name prefix, git/local path, or object's `name`.

Excluded package entries and their complete configuration never participate in semantic comparison, diff values, or resolution units. `local` and `remote` synchronize only ordinary packages, preserving each destination's own excluded entries; `skip` keeps both originals. No excluded entry is transferred from the other side or removed. Whole-file WebDAV writes may reserialize a destination's existing excluded entries without changing their values. Their relative order is preserved; absolute positions can shift when ordinary package counts change.

Missing `packages`, an empty array, and an excluded-only array compare as the same empty ordinary-package collection. A resolution can materialize `packages: []` (only on a side that already had the field; a side without the field does not get one created). Ordinary package equality still uses full JSON values, not npm identity deduplication. Even when `settings.json` is absent on one side, only its five allowed fields are synchronized, never a whole-file copy that could import excluded packages or private settings. Replacing an array with a non-array is rejected if it would lose excluded entries.

Plans contain no configuration values except package identities inside package block IDs. Full-file SHA256/ETag concurrency checks remain intact: changing even an excluded entry invalidates an existing plan. Regenerate plans after this script update.

Offline tests (no credentials or network required):

```bash
python -m unittest discover -s tests -v
```

See [`SKILL.md`](SKILL.md) for usage and scope. The sync covers seven fixed files (`AGENTS.md`, `auth.json`, `models.json`, `settings.json`, `presets-plus/config.json`, `web-search.json`, `extensions/pi-openai-toolkit/config.json`) plus the recursively synced `prompts/` directory (union of the files discovered on either side). MCP configuration/catalog review and Skill sync are out of scope.
