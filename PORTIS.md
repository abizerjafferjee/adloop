# Portis notes on this AdLoop branch

This is [kLOsk/adloop](https://github.com/kLOsk/adloop) with one safety patch
and one added tool (shared budgets).
The `portis` branch sits on upstream release 0.49.3 (`31fa115`, 4 December
2026), the version we last reviewed. It moved up from 0.42.0 (`41b4ee3`) on
6 December 2026; upstream still keeps the chat flow for apps without cards or
dialogs and has no shared-budget tool, so both Portis changes are still needed.

## What the patch changes

Upstream asks you to confirm every real change, either on an approval card or
in a confirmation dialog (MCP elicitation). If the app shows neither, upstream
falls back to the "chat flow": the AI's own `confirm_and_apply(dry_run=false)`
applies the change.

This branch fails closed instead. A real apply runs only when one of these is
true:

- you clicked Apply on the approval card,
- you accepted the confirmation dialog for that plan (each yes covers one
  apply and expires after two minutes), or
- `safety.allow_chat_approval: true` is set in `~/.adloop/config.yaml`.

Otherwise the call returns `CONFIRMATION_UNAVAILABLE` and nothing changes. Dry
runs are unaffected.

Files: `src/adloop/safety/approval.py` (`unconfirmed_apply_refusal`),
`src/adloop/safety/preview.py` (`ChangePlan.dialog_confirmed_at`),
`src/adloop/server.py` (`confirm_and_apply`) and
`tests/test_confirmation_dialog.py`.

## Added tool: `draft_shared_budget`

Upstream can change a budget's amount but cannot create a shared budget or
move campaigns onto one. `draft_shared_budget(campaign_ids, daily_budget,
budget_name)` does both in one atomic Google Ads mutate, through the normal
preview, dry run and confirm flow. It checks `max_daily_budget`, always needs
a double confirmation, and refuses at apply if any campaign's budget changed
after the preview. Old budgets are left untouched.

Files: `src/adloop/ads/shared_budgets.py` (all of the logic),
`tests/test_portis_shared_budgets.py`, plus two small hooks: one entry in the
dispatch table in `src/adloop/ads/write.py` (`_dispatch_ads_plan`) and the
tool wrapper in `src/adloop/server.py`. If upstream adds its own shared-budget
tool, compare and drop ours.

## Settings we rely on

Keep these in `~/.adloop/config.yaml`:

- `safety.allow_chat_approval: false` (the default). Turning it on removes
  the patch's protection.
- `safety.max_daily_budget`: one cap for every account, in each account's
  own currency. Set it to the smallest budget any customer should get.
- `safety.require_dry_run: true` until the confirmation dialog has been seen
  working in the app you use.

## Install

Run from this checkout, not `pip install adloop`. The PyPI package is not
necessarily the code we read. Keep `uv.lock` committed on this branch so
dependency versions stay fixed. Upstream ignores it, so add it with
`git add -f uv.lock`.

Claude Code runs it as the user-scope `adloop` server with
`ADLOOP_TOOLSETS=ads`, which exposes only the Google Ads tools:

```sh
claude mcp add adloop --scope user --transport stdio --env ADLOOP_TOOLSETS=ads -- "<this folder>/.venv/bin/python" -m adloop
```

```sh
uv sync --python 3.12
uv run adloop init
```

## Taking upstream updates

Never update automatically. To move to a newer upstream release:

1. `git fetch upstream`
2. Read the diff, especially `src/adloop/safety/` and anything that calls
   `.mutate(` or `confirm_and_apply`:
   `git diff 31fa115 upstream/main -- src/adloop/safety src/adloop/server.py`
3. Rebase `portis` onto the reviewed commit and run `uv run pytest`.
4. Update the commit and date at the top of this file.

### Remotes

- `origin` = our public fork, https://github.com/abizerjafferjee/adloop
  (its `main` follows upstream). `portis` is our branch.
- `upstream` = https://github.com/kLOsk/adloop
- To sync: in a worktree on `portis`, `git fetch upstream && git rebase upstream/main`,
  then `git push --force-with-lease origin portis`.

## Set up later

These were skipped in `adloop init` on 15 November 2026. You don't need to
rerun the wizard for any of them.

- **Tag Manager containers** for the sites we manage. First decide whether a
  site needs Tag Manager at all, since we build the sites and tags can go in
  the site code. If it does, create the containers, then add `gtm` to
  `ADLOOP_TOOLSETS`. The tools take the account and container on each call,
  so pinning a default in `gtm.account_id` / `gtm.container_id` is optional.
  Editing or publishing tags also needs `gtm.write_enabled: true` (it asks
  for extra Google permissions); custom HTML tags additionally need
  `gtm.allow_custom_html`.
- **Search Console properties** for the same sites. Add `gsc` to
  `ADLOOP_TOOLSETS`.
- **PageSpeed Insights API key** (optional). Add `web` to `ADLOOP_TOOLSETS`
  for page speed checks.
