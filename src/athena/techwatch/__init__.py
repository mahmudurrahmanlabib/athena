"""The daily tech and vulnerability watch (PRD R14).

Each product declares its stack, or Athena reads it from the repo's manifests. Once a day Athena asks the advisory
databases (OSV, GitHub Security Advisories, NVD) and any advisory feeds about that stack, and decides in code whether
each advisory applies: the package matches and our version is inside the affected range. Items that apply open an
internal case and alert the product's security owner. Items that don't are recorded with the reason. Items Athena
can't decide in code (no version, a free-text feed entry) open a case for the model to look at.

Everything here is behind the `vuln_watch` feature flag.
"""
