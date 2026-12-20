name: Yeezy monitor

on:
  schedule:
    - cron: "*/5 * * * *"   # GitHub's minimum is 5 min; runs can be delayed a few minutes
  workflow_dispatch:        # lets you press "Run workflow" manually

permissions:
  contents: write

concurrency:
  group: yeezy-monitor
  cancel-in-progress: false

jobs:
  check:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - run: pip install requests
      - name: Run monitor
        env:
          DISCORD_WEBHOOK: ${{ secrets.DISCORD_WEBHOOK }}
          DISCORD_BOT_TOKEN: ${{ secrets.DISCORD_BOT_TOKEN }}
          DISCORD_CHANNEL_ID: ${{ secrets.DISCORD_CHANNEL_ID }}
          SWELL_STORE_ID: ${{ secrets.SWELL_STORE_ID }}
          SWELL_PUBLIC_KEY: ${{ secrets.SWELL_PUBLIC_KEY }}
        run: python monitor.py
      - name: Save state
        run: |
          git config user.name "monitor-bot"
          git config user.email "bot@users.noreply.github.com"
          git add state.json
          git diff --cached --quiet || (git commit -m "update state" && git push)
