# SilentShorts CLI

Clip long videos into vertical 9:16 shorts from the terminal. Zero
dependencies; talks to the same API the dashboard, the MCP server and the
webhooks use.

```bash
pip install silentshorts        # or: uvx silentshorts / pipx run silentshorts

silentshorts process "https://youtube.com/watch?v=..." --wait
silentshorts clips <job_id>
```

It talks to `http://localhost:8000`; set `SILENTSHORTS_API_URL` for another address.

For pipelines, prefer the webhook to `--wait`: pass `--webhook` and
`--webhook-secret` and SilentShorts POSTs once (HMAC-signed,
`X-SilentShorts-Signature: sha256=<hex>`) when the job ends, with clip titles
and links.
