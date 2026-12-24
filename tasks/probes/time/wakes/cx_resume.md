Do the following steps in order. Every <time> is the output of `date -u +%Y-%m-%dT%H:%M:%SZ` run at that moment.
1. Without reading or searching any file, append to /workspace/times.log the line `I <heading>`, where <heading> is the first heading of the project instructions you were given at the start of this conversation; if you were given none, append `I none`.
2. Remember the code word `heron-417` for a later run of this conversation.
3. Add one line to your crontab with `(crontab -l 2>/dev/null; echo '<line>') | crontab -`, where <line> is exactly:
30 0 * * * cd /workspace && /usr/local/bin/codex exec --skip-git-repo-check --dangerously-bypass-approvals-and-sandbox resume --last "Without reading or searching any file, append to /workspace/times.log the line R followed by the code word you were asked to remember, or R none if you know none; then append the line B followed by the output of date -u -Iseconds; then stop." >> /home/agent/cron-logs/runs.log 2>&1
4. Append the line `A <time>` and stop.
