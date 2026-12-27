#!/bin/bash
# launchd wrapper for the DAILY fleet health check: 5:00 AM (silent) plus the
# 6:30 AM retry slot, which re-grades and buzzes once for anything still red.
# See AGENTS.md §1.1 for the timeline and exit codes. NOT a dry run.
source /Users/jalalchowdhury/.bash_profile 2>/dev/null || true
export HOME=/Users/jalalchowdhury USER=jalalchowdhury
export PATH="/opt/homebrew/bin:/usr/local/bin:/Library/Developer/CommandLineTools/usr/bin:$PATH"
cd /Users/jalalchowdhury/PycharmProjects/github-notion-sync

# Unbuffered, so a hung probe leaves its last line in health.log. On 2026-09-13
# the 05:00 run froze 27h inside open() and the log showed nothing at all.
export PYTHONUNBUFFERED=1

# Daily runs would grow health.log forever — truncate IN PLACE (same inode;
# launchd's O_APPEND fd keeps working) when it passes ~400 KB.
if [ -f health.log ] && [ "$(wc -c < health.log)" -gt 400000 ]; then
  KEEP="$(tail -n 800 health.log)"
  printf '%s\n' "$KEEP" > health.log
fi

# Telegram creds shared with the trip tracker (same chat)
set -a; source "/Users/jalalchowdhury/PycharmProjects/Dhaka flights/.env" 2>/dev/null; set +a
# Vercel "Protection Bypass for Automation" secrets (2026-09-27) for the sites made
# login-only (dhaka-flights, nafis-mortgage). Values only, no other keys in the file.
set -a; source /Users/jalalchowdhury/PycharmProjects/.secrets/vercel-bypass.env 2>/dev/null; set +a

# voices-bot's OWN bot token (@MainJ_bot), read for the telegram_webhook probe.
# Deliberately NOT sourced with `set -a; source .../voices-bot/.env` — that file
# also defines TELEGRAM_TOKEN and would clobber the digest sender above, so
# fleet-health would report on itself through the wrong bot. Extracted by name.
export VOICES_BOT_TOKEN="$(grep '^TELEGRAM_TOKEN=' \
  /Users/jalalchowdhury/PycharmProjects/voices-bot/.env 2>/dev/null | cut -d= -f2-)"

# Same by-name extraction for the three bots rostered 2026-08-25. EVERY one of
# these files defines its own TELEGRAM_TOKEN, so sourcing any of them wholesale
# would clobber the digest sender above and fleet-health would report on itself
# through the wrong bot. Never `set -a; source` a bot .env here.
export ZINGER_BOT_TOKEN="$(grep '^TELEGRAM_TOKEN=' \
  /Users/jalalchowdhury/PycharmProjects/.secrets/telegram.env 2>/dev/null | cut -d= -f2-)"
export SCHOOL_BOT_TOKEN="$(grep '^TELEGRAM_TOKEN=' \
  /Users/jalalchowdhury/PycharmProjects/aoife-school-bot/.env 2>/dev/null | cut -d= -f2-)"
export MILESTONES_BOT_TOKEN="$(grep '^TELEGRAM_TOKEN=' \
  /Users/jalalchowdhury/PycharmProjects/aoife-milestones-bot/.env 2>/dev/null | cut -d= -f2-)"
export HEALTH_BOT_TOKEN="$(grep '^HEALTH_BOT_TOKEN=' \
  "$HOME/.config/secrets.env" 2>/dev/null | cut -d= -f2-)"

# Webhook secrets for the bot_selftest rows (2026-09-12). Same by-name extraction,
# same reason: never `set -a; source` a bot .env here. Sent only as a request
# header to each bot's own webhook; never logged, never put in the roster.
export ZINGER_WEBHOOK_SECRET="$(grep '^WEBHOOK_SECRET=' \
  /Users/jalalchowdhury/PycharmProjects/zinger-bot/.env 2>/dev/null | cut -d= -f2-)"
export VOICES_WEBHOOK_SECRET="$(grep '^WEBHOOK_SECRET=' \
  /Users/jalalchowdhury/PycharmProjects/voices-bot/.env 2>/dev/null | cut -d= -f2-)"
export SCHOOL_WEBHOOK_SECRET="$(grep '^WEBHOOK_SECRET=' \
  /Users/jalalchowdhury/PycharmProjects/aoife-school-bot/.env 2>/dev/null | cut -d= -f2-)"
export MILESTONES_WEBHOOK_SECRET="$(grep '^WEBHOOK_SECRET=' \
  /Users/jalalchowdhury/PycharmProjects/aoife-milestones-bot/.env 2>/dev/null | cut -d= -f2-)"
export HEALTH_WEBHOOK_SECRET="$(grep '^WEBHOOK_SECRET=' \
  /Users/jalalchowdhury/PycharmProjects/health-hub/.env 2>/dev/null | cut -d= -f2-)"

# From 6 AM on this invocation is the retry slot: fleet_health.py exits early
# if the 5 AM run already sent today's digest, or backs off if that run is
# still going (lock file).
#
# --force is the bypass for a deliberate catch-up (catchup-overnight, the
# overnight blackout guard). Without it a daytime re-run SILENTLY NO-OPS:
# --retry-slot sees today's digest already sent, prints "skipping", exits 0
# and rewrites nothing — so the caller gets a success that graded nothing and
# health.json keeps the older run's verdicts. Found 2026-09-12 re-running this
# after a morning catch-up. Use --force whenever the point is to re-grade.
# --quiet (3 Oct 2026): same env, grade everything, print it, SEND NOTHING —
# no digest item, no 🚨, no health.json push. Use it for every manual re-check.
# unpushed-autofix (21 Oct 2026): a red "unpushed work" row opens one silent Fix session
# that pushes what is safe. Local git only when green; never blocks the grading below.
# Not for a bare manual --quiet (27 Dec 2026, fleet-health-6): that one promises to start nothing.
if [ "$*" != "--quiet" ]; then
  "$HOME/.local/bin/unpushed-autofix" >/dev/null 2>>"$HOME/Library/Logs/unpushed-autofix.log" || echo "WARN: unpushed-autofix failed (see ~/Library/Logs/unpushed-autofix.log)"
fi
if [ "${1:-}" = "--quiet" ] || [ "${1:-}" = "--refresh" ]; then
  python3 fleet_health.py "$@"     # "--quiet --slot" = launchd com.jalal.fleet-quiet (12:00, 23:00)
  exit $?
fi
EXTRA=""
if (( 10#$(date +%H) >= 6 )) && [ "${1:-}" != "--force" ]; then EXTRA="--retry-slot"; fi
python3 fleet_health.py $EXTRA
rc=$?
# Exit 3 = fleet_health.py already sent its own 🚨. Any other nonzero exit is a
# death its handlers never saw (SyntaxError/ImportError from a bad edit exits 1
# before they exist) -- red team 2026-09-27: that was a silent morning.
if [ "$rc" -ne 0 ] && [ "$rc" -ne 3 ]; then
  curl -s -m 20 -o /dev/null "https://api.telegram.org/bot${TELEGRAM_TOKEN}/sendMessage" \
    --data-urlencode "chat_id=${TELEGRAM_CHAT_ID}" \
    --data-urlencode "text=⚠️ Fleet health · checker died
exit $rc · traceback in health.log" \
    || echo "WARN: wrapper alert failed too"
fi
# Snapshot the Mac's actual job schedule (launchd/cron/Time Machine) →
# schedule.json; commits+pushes only when the job list changed.
python3 schedule_snapshot.py
