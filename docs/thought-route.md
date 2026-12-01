# JARVIS thought-route rollout

## Server files and permissions

- `/etc/jarvis/thought-route.json` - owner `jarvis:jarvis`, mode `0600`; parent `/etc/jarvis` mode `0700`.
- `/etc/jarvis/thought-route.key` - owner `jarvis:jarvis`, mode `0600`; parent directory mode `0700`.
- `/etc/systemd/system/jarvis-daemon.service.d/thought-route.conf` - owner `root:root`, mode `0644`.

The JSON contains exactly `model`, `provider`, `base_url`, `api_mode`, `context_length`, `reasoning_effort`, and `key_file`; `fallbacks` is forbidden. The daemon creates `engine-home/inner-config.yaml` and `engine-home/inner-home/config.yaml` under its existing private data root. These are runtime pins, not operator-managed files. Do not edit the shared engine pin, route group, shared model config/key, database schema, voice gateway, or web config for this feature.

## Rollout

`JARVIS_THOUGHT_CONFIG` belongs on `jarvis-daemon.service` only. That process uses it both for thought-phase routing and for K1's in-process reviewer identity; configure it in the daemon unit drop-in, not the voice gateway. The voice gateway is unchanged and does not need this variable. If `JARVIS_THINKING_MODEL` is also set on the daemon, it must identify the configured route model; a mismatch leaves K1 without reviewer candidates (fail-closed).

1. Back up the current daemon code and exact systemd drop-ins. Record SHA-256 hashes of the shared model config, `engine-home/config.yaml`, and `route-group.json` if present. Do not alter shared route files.
2. Install the new code during the normal deployment window. Create the private route JSON and key file with the ownership and modes above. Keep key material out of JSON, shell history, argv, and logs.
3. Add the drop-in to `jarvis-daemon.service` with `Environment=JARVIS_THOUGHT_CONFIG=/etc/jarvis/thought-route.json`. Run `systemd-analyze verify` on the unit/drop-in and check the daemon account can read both files. Confirm the JSON has exactly the required keys.
4. Start `jarvis-daemon.service` using the normal release procedure. Confirm heartbeat exposes `thinking_model_route.model` and `.base_url` without a key while `model_route` remains the shared status. Confirm thought/question/question_review/reflection and unlisted phases use the thought endpoint; chat/outreach/task/digest/distill/execute/search/secretary plus web and voice remain shared. Do not use a real-model call as code acceptance.
5. Re-read and compare shared model config, shared engine pin, and route-group hashes. Confirm the thought pin is `engine-home/inner-config.yaml` and thought requests did not write the shared pin or route group.

## Rollback

1. Stop only `jarvis-daemon.service` during the normal deployment window.
2. Remove the thought-route drop-in and restore the backed-up daemon code/configuration. Keep the thought JSON/key and thought pin private until rollback validation completes; then remove only those dedicated files if no longer needed.
3. Start the daemon using the normal release procedure. Verify heartbeat no longer reports `thinking_model_route` and shared model routing works.
4. Compare the shared model config, shared engine pin, and route-group hashes with the pre-rollout values. Do not restore or rewrite them unless their hashes changed; investigate any unexpected change before proceeding.

When `JARVIS_THOUGHT_CONFIG` is unset, the shared-route path remains unchanged. When set, configuration, key, permission, or schema failures are startup errors; no fallback to the shared or official route is allowed.
