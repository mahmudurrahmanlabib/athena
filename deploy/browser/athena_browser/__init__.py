"""Athena's browser service: one headless Chromium, one closed-off context per run, every request through a checking proxy.

It runs in its own container (`--profile browser` in docker-compose.yml) so Athena itself never needs a browser. Only
Athena talks to it, over the compose network and with a shared secret (BROWSER_SERVICE_TOKEN)."""
