# Open Questions

Single discoverable register of unresolved questions for `georg-herald`.
IDs (`Q-NNN`) are stable: never reuse a retired ID; update status in place
and link the governing decision when a question is resolved.

| ID | Question | Status | Recommendation | Decision authority | Review trigger | Governing decision / link |
|----|----------|--------|----------------|--------------------|----------------|---------------------------|
| Q-001 | Where do St. Paul's private operational values and the offline `HERALD_SECRET_KEY` backup custody live? | held | Target St. Paul's Georg Vault once live | Xan | St. Paul Georg Vault launch | [LT-1](recovery-findings.md) |
| Q-002 | Which automated off-host sync target (S3 vs. R2) backs up the nightly SQLite `sqlite3 .backup` output + `data/media`, and what is the clean-container restore rehearsal schedule? | held | Target St. Paul's Georg Vault + chosen bucket once live | Xan | St. Paul Georg Vault launch | [LT-2](recovery-findings.md) |
| Q-003 | For live St. Paul BYO Plivo onboarding, which caller-ID path (Plivo DID Attestation A vs. Verified Caller ID OTP Attestation B) and when is the A2P 10DLC campaign submitted? | open | Day-1 voice with Verified Caller ID or DID; gate SMS on approved 10DLC | Xan | Before first live St. Paul parish blast | [ADR 0001](adr/0001-plivo-mpc-voice-and-sms-channels.md) |
| Q-004 | What are the ACS Technologies Realm partner API certification and incremental sync terms for the V2 `RealmApiProvider`? | open | Keep CSV + pasted text as the V1/V2 baseline until partner terms are confirmed | Xan | ACS partner access granted | [ADR 0002](adr/0002-chms-adapter-and-realm-ingestion.md) |
| Q-005 | What is the external Georg-managed Plivo sub-account seam contract for hosted V2? | open | Keep billing/provisioning outside this AGPL repo behind `TelephonyProvider` | Xan + Chief Architect | Before Georg-hosted paid Herald launch | [ADR 0003](adr/0003-standalone-first-and-platform-seam.md) |
