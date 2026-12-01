# release-2 provenance regression (offline evidence)

Production remained read-only. Seven SQLite `.backup` snapshots were made under a private mode-0700 server directory. No model was called.

## Deterministic reproduction

The mind ledger retains the `model_call` context and paired `model_response` for both failed rounds. Replaying those exact responses with 503dcbdf reproduces `ValueError: Invalid thought provenance` in both rounds.

- Round 8825 (2026-11-01 12:58 CST): the rejected `gap:` ref appears only as `topic_escalations[].topic`. The displayed gap is outside the bounded round's three allowed evidence IDs.
- Round 8826 (12:59 CST): the rejected hex32 ref appears at `k0_feedback.turn.turn_id` and `k0_feedback.requests[].turn_id`. It is also outside that round's three allowed evidence IDs. Earlier local `t1`/`t2` refs remain valid and are not the cause.
- Both contexts expose three escalation topic identifiers, one K0 turn identifier (twice), and two pending-perception IDs. The pending-perception IDs are canonical events and are already allowed. Neither context enables `think_plan` or `think_schedule`.

Rebuilding `ContextMind.context()` from the same copied ledger with a fail-if-called model confirms the difference: 503dcbdf emits `k0_feedback` and three `topic_escalations`; 6b283082 emits neither. Their allowed-ref constructor is unchanged. The old code given the new context still rejects the second original response, confirming a context/validator contract mismatch rather than newly permitted evidence.

## Exclusions and scope

- The two added epiphany `id` objects in the inner-runtime diff are internal sweep data, not model context.
- `think_plan.due_todos[].id` is another non-evidence control ID, but the affected production ledger has no todo table and both failing contexts omit this feature.
- `think_schedule.facts()` contains counts/times/reasons, no reference IDs.
- Hosted inventory prompt rendering exposes descriptions/addresses, not inventory `id` fields.
- Sir profile/KG IDs and capability/question IDs already have separate cleanup rules.
- Existing legacy issues (timeline IDs, refs nested inside old recalled rows, arbitrary hallucinated refs) are outside the two proven failure causes and must remain rejected.

The hotfix removes only explicitly presented governance control identifiers from thought refs, retains allowed evidence and earlier local refs, and continues rejecting every other unknown ref. It does not add to `allowed_refs` or rewrite a ref into evidence.

## Verification

- Both original production responses pass the pure validator after the fix: round 8825 retains 2 thoughts, round 8826 retains 3 thoughts. Each removes exactly one control ref; the evidence allowlist remains 3 in each round.
- Negative control removes only the control-ref cleanup block, leaving collection/callers/diagnostics unchanged. All 9 selected topic/K0-reference regressions turn red. Original output excerpt:

  ```text
  packaging/inner_runtime.py:1183: in validate
      raise error
  E   ValueError: Invalid thought provenance
  9 failed, 12 deselected in 1.24s
  pytest-exit=1
  ```

- Final core group (24 new provenance tests, K0 self-tasks, mind governance, inner loop/model/retry, thought format/envelope, evidence, aliases, degradation, flat gaps, metrics and quota replay): `310 passed, 193 subtests passed in 37.77s`; exit 0.
- Other directly dependent tests (context budget, delegation, duplicate questions, curiosity/DLC, prompt budget, local freshness, outreach, self-skill, senses, think plan/schedule, VOI): `516 passed, 25 subtests passed in 281.72s`; exit 0.
- Bounded runtime/wiring and export tests: `38 passed, 3 failed in 33.42s`. All three failures reproduce on unmodified 503dcbdf: resident poll expects 1 but gets 0; export's old envelope assertion expects rejection of `{}`; export expects `JSONDecodeError` where the current parser raises `ValueError`. They are outside this hotfix and were not changed.
- Chat entry slow integration group: `90 passed, 168 subtests passed in 1083.41s`; exit 0. The server lacks the timeout-marker plugin, so this run explicitly registered the marker without changing repository config.
- `ruff check` passes on all modified Python files. `git diff --check 503dcbdf HEAD` passes after removing the test file's extra trailing blank line.
- Replays and tests use copied data or synthetic inputs only. No model is invoked and no production service is restarted.
