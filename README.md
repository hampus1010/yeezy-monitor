# Yeezy.com Monitor

A scheduled monitor for **yeezy.com only**. It does not query other retailers or marketplaces.

## What it tracks

- New products and removed products
- Product activation/visibility changes
- Product price and sale-price changes
- Product stock status and stock-level changes
- Variant changes, including size-level stock when Yeezy.com's product API exposes it
- Product images and direct product links in Discord alerts

The monitor runs every five minutes through GitHub Actions (GitHub may delay scheduled runs). The existing `state.json` remains the current comparison snapshot. `database.py` adds a SQLite history in `monitor.db`, recording product snapshots and field changes. The workflow commits both files so history survives between scheduled runners.

## Important data limits

The monitor can only report fields exposed by Yeezy.com's public storefront API. If a variant has no stock value, it will be shown as unavailable/unknown rather than guessed. The storefront's product creation date is not treated as a confirmed future release date. No third-party retailer, news, or rumour feeds are included.

## GitHub Actions secrets

Configure the existing Discord and Swell secrets in the repository's Actions secrets:
- `DISCORD_WEBHOOK` (or `DISCORD_BOT_TOKEN` + `DISCORD_CHANNEL_ID`)
- Optional: `DISCORD_ROLE_ID`, `DISCORD_WEBHOOK_FRIEND`
- Optional: `SWELL_STORE_ID`, `SWELL_PUBLIC_KEY` (the monitor can attempt key discovery if the public key is not set)

Never commit Discord tokens, webhooks, or API keys to the repository.
