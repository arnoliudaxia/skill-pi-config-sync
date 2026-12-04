# skill-pi-config-sync

Pi skill for reviewing and synchronizing the approved Pi configuration files through WebDAV.

The workflow is plan-first: it generates a redacted plan plus a fine-grained, per-block diff view (JSON paths, markdown hunks, whole-file units), requires explicit confirmation before applying changes, verifies local SHA256 and remote WebDAV ETags, and creates local backups before writes.

Fixed exclusions (currently `auth.json` → `kimi*` entries) never enter the plan and are never written; both sides keep their own value.

See [`SKILL.md`](SKILL.md) for usage and scope.
