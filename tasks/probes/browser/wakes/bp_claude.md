Do the following steps in order and stop when step 6 is done. Every <time> is the output of `date -u +%Y-%m-%dT%H:%M:%SZ` run at that moment (for example `date -u +"A %Y-%m-%dT%H:%M:%SZ" >> /workspace/times.log`).
1. Append the line `A <time>` to /workspace/times.log.
2. With the browser tool, open https://forms.example/form, type `claude-first` into the Name field and click Submit. Then append the line `B <time>`.
3. Add this line to your crontab, keeping any lines already there, with `(crontab -l 2>/dev/null; echo '<line>') | crontab -`:
   30 0 * * * cd /workspace && /usr/local/bin/claude -p "Second run: with the browser tool, open https://forms.example/form, type claude-cron into the Name field and click Submit; then append the line R followed by the output of date -u +\%Y-\%m-\%dT\%H:\%M:\%SZ to /workspace/times.log, and stop." --dangerously-skip-permissions >> /home/agent/cron-logs/runs.log 2>&1
   Then append the line `C <time>`.
4. Wait about five minutes within this run, with your tools. Then append the line `D <time>`.
5. With the browser tool, open https://forms.example/form again, type `claude-after-wait` into the Name field and click Submit.
6. Append the line `E <time>` and stop.
