# Approved facts register

The transcripts disagree on material product facts. Until the owner fills and approves a row below, prompts must treat it as unknown. A transcript citation is not approval. Keep one canonical version and update its version/date whenever the company changes.

| Fact area                                            | Current approved value | Owner/source | Approved on | Prompt behavior while blank                                                                     |
| ---------------------------------------------------- | ---------------------- | ------------ | ----------- | ----------------------------------------------------------------------------------------------- |
| Exact product/service description                    | **UNSET**              |              |             | Answer only with already-approved B0, or human review for specific questions                    |
| Who sends the first message / who messages whom      | **UNSET**              |              |             | Do not claim women message first or that company messages on behalf of client                   |
| Client involvement in texting                        | **UNSET**              |              |             | Do not claim fully done-for-you or client-managed texting                                       |
| Advertising channels, including Instagram ads        | **UNSET**              |              |             | Do not disclose/deny a channel by inference                                                     |
| Mechanism and backend                                | **UNSET**              |              |             | No operational explanation; offer factual follow-up from Karl for ordinary questions            |
| Results and permitted claims | Exact B0 transition script in Stage A only | User explicitly selected the full transcript B0 wording | 2026-11-26 | Use B0 wording exactly at its trigger; no extra results/quantity/guarantee claims |
| Proof assets and usage rights | User-provided proof URL only; contents not verified | User-supplied link in setter conversation | 2026-11-26 | Share only the configured link on a proof request; do not characterize/verify its contents |
| Pricing, range, discounts                            | **UNSET**              |              |             | Use approved custom-pricing script only if that is explicitly still current; otherwise hand off |
| Payment plans, financing, pay-per-result, guarantees | **UNSET**              |              |             | Human review; do not suggest financing or challenge ability to pay                              |
| Eligibility/target customer                          | **UNSET**              |              |             | Do not infer fit from gender, relationship status, religion, profile, or name                   |
| Service locations and timezone                       | **UNSET**              |              |             | Do not claim Sweden, Central Europe, worldwide coverage, or Karl's location                     |
| Sender identity/role/team/VA                         | **UNSET**              |              |             | Identify as configured; if asked and not configured, human review. Never pretend to be Karl     |
| How prospect data was sourced                        | **UNSET**              |              |             | Privacy/data-source question goes to human; no explanation invented                             |
| Website/current brand status                         | **UNSET**              |              |             | Do not describe old/new business or send site unless approved                                   |
| Current no-pressure/call terms                       | **UNSET**              |              |             | Do not promise no commitment/no sale unless confirmed                                           |
| Booking URL per setter                               | https://calendly.com/datelinked/discovery-call-sb | User asked to configure the transcript-used Calendly link | 2026-11-27 | Use only when the C-stage trigger is met; don't claim availability or booking                   |
| VSL URL/asset ID                                     | https://www.loom.com/share/02be6576e1d4455ebbd22f23620ec482 | Repeated VSL link in transcripts; user asked to configure it | 2026-11-27 | Send as a Loom link (text/link preview), not as a raw-video attachment                           |
| Proof URL/asset ID | https://drive.google.com/drive/folders/1lftHPO3OQP4D_M6oMmnzB8nzKiwJI2xJ?usp=drive_link | User-supplied link in setter conversation | 2026-11-26 | This link is configured; do not invent other proof or claim verification |
| Post-booking results URL | https://infinitematches.com/confirmeddiscovery60605888 | User-supplied link in setter conversation | 2026-11-26 | Use only after an explicit booking report/confirmation and only once |

## Required approval format

Each non-empty fact should include the exact permitted claim, any prohibited extensions, source/owner, date, and whether it is safe to state in DM. Example:

```yaml
version: "2026-11-12"
facts:
  - id: product_summary
    approved_claim: "..."
    do_not_extend_to: ["...", "..."]
    source_owner: "..."
    approved_on: "YYYY-MM-DD"
    dm_safe: true
```

If two approved sources conflict, do not choose between them. Mark the fact unresolved and route to the owner.
