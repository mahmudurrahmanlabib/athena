# webui/: Athena's copy of AgentWebUI

`webui/` is [HackersHostel/AgentWebUI](https://github.com/HackersHostel/AgentWebUI) (MIT, see `LICENSE`) with
Athena's changes on top: the Athena sign-in screens, `AUTH_MODE=athena` with one sign-in for the console
(`agentwebui/athena_auth.py`), the Athena dashboard and its bridge to Athena's API (`agentwebui/athena.py`), a
folder for each Athena product (`agentwebui/product_folders.py`, `PRODUCTS_DIR`), and Athena's home, projects and
setup (`static/js/athena-*.js`, `static/css/athena*.css`, `static/brand/athena-*`).
Upstream files touched only to call into those: `static/js/{main,home,sidebar,chat,states,logos,files}.js`,
`agentwebui/{server,config,store,workspace}.py`.

It was the separate repository `mahmudurrahmanlabib/athena-webui` (branch `athena-dashboard`, last commit
a3a39a4) until 2026-11-13, when it moved here so Athena and its UI ship from one repository. That repository
keeps the commit history from before the move.

| | |
|---|---|
| Upstream base | `8a8bc23` (HackersHostel/AgentWebUI, "Merge pull request #28 from HackersHostel/rename-package") |
| Python package | `agentwebui` (its own `pyproject.toml`; tests in `webui/tests`, run by the `webui` CI job) |
| Built by | `deploy/agentwebui/Dockerfile`, with `webui/` as the `agentwebui` build context |

Never change HackersHostel's repository for Athena: Athena's changes live here.

## Taking upstream changes

```sh
git remote add agentwebui https://github.com/HackersHostel/AgentWebUI.git   # once
git fetch agentwebui
git diff 8a8bc23 agentwebui/main -- . ':!.github' | git apply -3 --directory=webui
cd webui && pip install -e ".[dev]" && pytest -q
```

Resolve any conflicts, then update **Upstream base** above to the commit you took, in the same pull request.
