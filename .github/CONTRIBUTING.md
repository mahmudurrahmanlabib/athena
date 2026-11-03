# Contributing to Athena

## Workflow

1. Open or pick an issue. Use the issue forms (bug, feature, task); blank issues are disabled.
2. Branch from `main`. Don't push to `main` directly; it is protected and rejects direct pushes.
3. Open a pull request using the template and link the issue (`Closes #123`).
4. CI (`ruff` + `pytest` on Python 3.11–3.13) must pass.
5. Get the required reviews (below). Resolve every review conversation.
6. Merge with **Squash and merge**. The branch is deleted automatically.

## Review rules on `main`

- Anyone with access can open a pull request.
- **Every PR needs two approvals, from both maintainers**: `mahmudurrahmanlabib` and `ma-04`. No exceptions.
- GitHub doesn't let you approve your own PR, so a PR opened by a maintainer can never be merged. Maintainers push their branch, and another contributor opens the PR from it so that both maintainers can approve.
- Enforced by the `maintainer-approval` status check plus the two-approval and code-owner requirements in the branch ruleset. Nobody can bypass these, admins included.
- New commits dismiss existing approvals, and the most recent push must be approved by someone other than the person who pushed it.
- Force pushes and deletion of `main` are blocked, and history stays linear.

## Project timeline

Work is tracked on the [Athena Roadmap](https://github.com/users/mahmudurrahmanlabib/projects/8) project. Issues from the forms are added to it. Maintainers set Priority, Size, Start date and Target date during triage, which places them on the Timeline view.

## Local checks

```bash
pip install -e ".[dev]" ruff
ruff check src tests
pytest -q
```

## Security

Never commit secrets, tokens or customer data. Report vulnerabilities privately as described in [SECURITY.md](../SECURITY.md).
