# Jarvis Feeds

A Home Assistant add-on repository holding one add-on: **Jarvis Feeds Service**
(`jarvis-feeds/`). It moves the Jarvis One fetch tier — camera stills,
house states, and raw weather payloads — off agent-run jobs and into Home
Assistant itself ("HA as the engine, Muse as the brain"), publishing to a
private Cloudflare R2 bucket that Jarvis reads through an authenticated
Worker gate (see `worker/`).

No secrets live in this repository. The add-on's R2 credentials are entered
as add-on options inside Home Assistant at install time, and the feed's
read secret is a Cloudflare Worker secret.
