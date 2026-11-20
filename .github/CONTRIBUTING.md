# Contributing to Athena

## Workflow

1. Open or pick an issue. Use the issue forms (bug, feature, task); blank issues are disabled.
2. Branch from `main`. Don't push to `main` directly; it is protected and rejects direct pushes.
3. Open a pull request using the template and link the issue (`Closes #123`).
4. CI (`ruff` + `pytest` on Python 3.11–3.13) must pass.
5. Get the lead maintainer's approval (below). Resolve every review conversation.
6. Merge with **Squash and merge**. The branch is deleted automatically.

## Review rules on `main`

- Anyone with access can open a pull request.
- `mahmudurrahmanlabib` is the lead maintainer. A PR merges once the lead approves it, and no one else's approval counts toward merging. Reviews from `ma-04` and others are welcome but optional.
- The lead can merge their own PRs without a review.
- New commits dismiss the lead's approval, and every review conversation must be resolved.
- CI must pass on every PR, including the lead's. Force pushes and deletion of `main` are blocked for everyone, and merges are squash-only.

## Project timeline

Work is tracked on the [Athena Roadmap](https://github.com/users/mahmudurrahmanlabib/projects/8) project. Issues from the forms are added to it. Maintainers set Priority, Size, Start date and Target date during triage, which places them on the Timeline view.

## Local checks

```bash
pip install -e ".[dev]" ruff
ruff check src tests plugins
pytest -q
```

## Security

Never commit secrets, tokens or customer data. Report vulnerabilities privately as described in [SECURITY.md](../SECURITY.md).
