# QA maintenance policy

- Every product behavior change or new feature must add or update the corresponding machine-readable QA case in `app/qa/data_signal_cases.json`.
- Keep each case traceable with a stable QA ID, priority, preconditions, inputs, procedure, expected result, failure criteria, and automation mode.
- Regenerate `docs/qa/data-signal-qa-matrix.md` with `analyst qa render-catalog` after catalog changes.
- Add or update deterministic tests for changed data integrations, signal rules, API contracts, and UI behavior. Preserve regression fixtures for older signal strategy versions.
- Before handoff, run the relevant `gate`, `live`, and `e2e` QA modes in proportion to the change. Do not clear a P0 failure without recorded evidence.

# Release promotion policy

- For the combined KR/US release currently in progress, the operator's 2026-10-13 blanket approval covers the forward-only regular-session cutover with frozen historical publications and production promotion. Do not repeat the resolved cutover or candidate-approval question. Continue proportional QA and immutable-artifact verification; this approval does not make failed checks pass or authorize unrelated destructive actions.

- Treat an approved product merge to `main` as production release intent. A production deployment must pass the deterministic pytest and QA gate. QA-only changes do not trigger automatic deployment.
- Build one immutable OCI image for the tested `main` commit, record its source SHA and digest, and deploy that exact digest to the enabled web/collector services without rebuilding. Include the US service in automated deployments and routine QA only when the repository variable `US_MARKET_SERVICE_ENABLED` is explicitly true.
- Staging is optional and remains available for manual diagnosis or explicitly requested high-risk observation; it is not a prerequisite for the normal `main` production path.
- After deployment, verify each enabled production surface against the checked-out source version and asset hashes and wait for current critical data. A parity or readiness failure is a failed release.
- Run read-only live QA after every deployment and retain its complete evidence. Operational/provider P0 findings remain visible as workflow warnings and follow-up evidence; they do not retroactively undo an exact-image deployment whose deterministic gate, parity, and critical-data readiness passed.
- Keep the previous known-good image digest recoverable for rollback. A source change creates a new candidate and must pass the gate again.
