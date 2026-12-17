# Tools Hub

Flask app behind tools.ranomics.com: auth, a USD wallet, and one route per tool. GPU work runs on Modal. `README.md` has the tool table and the layout. `ALERTING.md` documents the Railway deploy gate.

## How work runs here
- One `/hub-lead` session owns the board (`hub-lead-board` in this repo's memory). Read the board and the open-items register before starting. Workers are capped at three. A wording, comment or citation finding goes to the lead's batch list, not to a new session.
- Do not edit in the main checkout. It is shared between sessions and often sits on a feature branch. Work in a worktree cut from `origin/main` after a fresh `git fetch`, and write the ref as `origin/main`, because a local `main` can be stale.
- Trunk is `main`. Railway deploys the web app from `main` and waits for CI. `.github/workflows/deploy-modal.yml` deploys the Modal apps.

## Tests
- Use the main checkout's interpreter by absolute path. A worktree has no venv of its own, and bare `python` has no pytest:
  `C:\Users\lab\Documents\Claude_projects\tools-hub\venv\Scripts\python.exe -m pytest -q`
- The full suite runs for several minutes, so give it a long timeout.
- With the repo-root `.env` present, a test that imports `app` reads and writes the production database. A green run is not proof of ownership or isolation behaviour.
- Never `rm -rf tmp`. It holds tracked files.

## Leo's standing decisions
- GPU spend needs his approval for each job, never per session. Offer the cheapest option that answers the question first, with a price on each.
- Redeploy a GPU app only when that tool has no pending or running job. Leo runs that check himself.
- No numbers before a paid run: no estimated price, no estimated time, no maximum charge. No hourly GPU rate anywhere.
- No free tiers, free run counts or monthly allowances. Do not propose them.
- Customer-facing copy is written in full sentences with no dash separators, and says "cloud GPU", never a chip name.
- OpenDDE: the live tool runs the 2.0.0 code on v1 weights. The v2 weights are internal only and must not be named in this repo. `tests/test_opendde_pins.py::test_v2_weights_are_never_named_in_code` guards that, so do not weaken it.

## Code map
`graphify-out/GRAPH_REPORT.md` is a generated map of the code. It exists only in the main checkout, because the folder is gitignored and a worktree has none. Check the report's date before relying on it. When it is old, read the code instead.
