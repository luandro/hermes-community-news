# Changelog

## v1.1.1 (2026-12-07)

Fix: DM full-audio delivery (the `matinta` MCP server) never started.

- `config.yaml` MCP paths used `${HERMES_HOME}`, which under a multiplexed
  gateway resolves to the shared Hermes home (`~/.hermes`), never the profile
  root — the server failed with "missing executable", parked, and
  `send_full_news` never registered, so DM requests for full news + audio got
  "a ferramenta que gera o áudio não está disponível".
- Now uses the `${userHome}` MCP context var (OS home), which works under both
  a multiplexed gateway and direct `hermes -p` runs. Install name must be
  `matinta` (documented; the shipped paths assume it).
- README: venv setup now uses `uv` (plain `python -m venv` can produce a broken
  env); install command fixed to `--name matinta`; new "Upgrading from v1.1.0"
  section — `hermes profile update` preserves `config.yaml`, so existing
  installs must hand-edit `mcp_servers.matinta` or re-update with
  `--force-config`.

No `bot/` code changes (identical to v1.1.0 archive of dev HEAD).

## v1.1.0 (2026-12-06)

Regional gate (hard Amazon-only, fail-closed), theme matcher fix, seed prune,
runtime data at profile root.
