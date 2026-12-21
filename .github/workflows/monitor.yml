name: Yeezy monitor

on:
  schedule:
    - cron: "*/5 * * * *"   # GitHub's minimum is 5 min; runs can be delayed a few minutes
  workflow_dispatch:        # lets you press "Run workflow" manually
    inputs:
      test_last:
        description: "Test: post the latest product to Discord (no state change)"
        type: boolean
        default: false

permissions:
  contents: write

concurrency:
  group: yeezy-monitor
  cancel-in-progress: false

jobs:
  check:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
          cache: pip
          cache-dependency-path: monitor.py
      - run: pip install requests
      - name: Run monitor
        env:
          DISCORD_WEBHOOK: ${{ secrets.DISCORD_WEBHOOK }}
          DISCORD_WEBHOOK_FRIEND: ${{ secrets.DISCORD_WEBHOOK_FRIEND }}
          DISCORD_BOT_TOKEN: ${{ secrets.DISCORD_BOT_TOKEN }}
          DISCORD_CHANNEL_ID: ${{ secrets.DISCORD_CHANNEL_ID }}
          DISCORD_ROLE_ID: ${{ secrets.DISCORD_ROLE_ID }}
          SWELL_STORE_ID: ${{ secrets.SWELL_STORE_ID }}
          SWELL_PUBLIC_KEY: ${{ secrets.SWELL_PUBLIC_KEY }}
          TEST_LAST: ${{ inputs.test_last }}
        run: python monitor.py
      - name: Save state
        run: |
          git config user.name "monitor-bot"
          git config user.email "bot@users.noreply.github.com"
          git add state.json
          if ! git diff --cached --quiet; then
            git commit -m "update state"
            git pull --rebase origin "${GITHUB_REF_NAME}"
            git push
          fi
