# Seerr Resolve

Experimental, unofficial extension for [Seerr v3.5.2](https://github.com/seerr-team/seerr/tree/v3.5.2). Preserve an explicit season request when identifiers disagree. Separately, recheck approved requests for missing media without giving a search helper authority to grab releases directly.

**Development preview, not a production release.** No hosted service, credentials, user data or prebuilt image. Use a disposable single-instance lab with synthetic accounts, isolated storage, and no real download client. Never point a test instance at a production library or cloned production credentials.

## Two independent pieces

- `seerr.patch` adds an opt-in TV request path, a per-owner status and cancellation view, and a JSON queue. The resolver checks original and localized names, identifiers, reverse lookup, year and seasons. A match by title alone cannot promote. Submission goes through Seerr's request code as the requester. A request ID is not proof of monitoring or import.
- [Companion](companion/README.md) runs independently. Start with its synthetic suite and read-only check. Search commands, a loopback Torznab adapter and restricted movie profile recovery are separate opt-ins. No series-wide quality fallback. Do not replace working feeds or enable live writes for a trial.

## Reproduce locally (Linux, Python 3.12+, Git, Node 22.23.5, pnpm 10.24.0)

```sh
(cd companion && python3 -m unittest discover -v)
python3 tools/prepare.py upstream
cd upstream
pnpm install --frozen-lockfile --ignore-scripts
TS_NODE_PROJECT=server/tsconfig.json node --no-experimental-strip-types -r ts-node/register/transpile-only -r tsconfig-paths/register --test server/lib/resolveQueue.test.ts
pnpm exec tsc --noEmit -p server/tsconfig.json
pnpm exec tsc --noEmit -p tsconfig.json
```

The helper checks the upstream commit and refuses existing destinations. The commands above test source, not native dependencies or a runnable image. For an isolated pilot build the patched tree with Seerr's Dockerfile. Use a new persistent config volume, one writer, and `RESOLVE_ENABLED=true` at runtime. Set `RESOLVE_PILOT_USER_IDS` to a comma-separated list of positive Seerr user IDs; an absent or invalid list enrolls nobody. Only signed-in browser sessions can use the queue. Automatic promotion additionally requires `RESOLVE_PROMOTION_ENABLED=true`; leave it off for intake-only tests. Shared season reservations also protect against conflicting native edits by other users. Drain or reconcile pending reservations before removing a user from the list. Optionally mount the companion status directory read-only and set `RESOLVE_STATUS_FILE` to the absolute path of `status.json` inside Seerr. Mount the directory, not a single file: updates use atomic replacement. Keep the database and secrets out of that mount by publishing a separate copy of the status file. A failed worker can leave stale status.

## Boundaries and rollback

The queue uses a process-local lock and `resolve-queue.json` under the config directory. It requires selectable seasons and default settings for deferred requests. No title-only interest, advanced override persistence, or proof of episode-order equivalence. A provider outage can delay a normally valid request. Test account permissions, quotas, approvals, status privacy, cancellation, process restart, conflicting mappings, and ordinary film/TV requests before considering deployment. Verify a monitored handoff and an eligible import separately. CI checks patch drift against the latest release, not runtime compatibility with it.

To stop: stop scheduling searches, recover any outstanding profile journal as documented in the companion guide, revert test feed routing and stop the listener. Disable the feature and restart Seerr or restore the pinned stock image. Retain the queue, database, and journal. Disabling cannot undo already submitted requests or searches. Reconcile those in the owning application before reactivation.

MIT; includes changes to Seerr, see LICENSE.
