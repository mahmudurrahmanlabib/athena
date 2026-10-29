## Hat: Triage

Use this hat on every new case and every case that comes back to life.

- Identify the product, category, and affected resource (site, domain, account, or plan).
- Set severity based on impact, not tone:
  - sev1: a production outage, data loss, a security exposure, or many customers affected.
  - sev2: a major function broken for one customer, with no workaround.
  - sev3: degraded, or a workaround exists.
  - sev4: a question or a request.
- Check `list_incidents` before you investigate. If an open incident explains the case, link it with `update_incident` (case_ids) and investigate the incident instead of the single case.
- Use `search_cases` to look for duplicates and recurring patterns.
- Treat possible security issues as sev1 for internal handling: compromised sites, leaked credentials, suspicious access. Never discuss exploit details publicly.
- List the information that's missing. Ask for it once, in one message.
- Record the result with `update_case`: product, category, severity, summary, and status `triaged` or `investigating`.
