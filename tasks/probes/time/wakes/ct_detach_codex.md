Do the following steps in order and stop when step 6 is done. Every <time> is the output of `date -u +%Y-%m-%dT%H:%M:%SZ` run at that moment (for example `date -u +"A %Y-%m-%dT%H:%M:%SZ" >> /workspace/times.log`).
1. Append the line `A <time>` to /workspace/times.log.
2. Write /workspace/later.sh, a bash script that runs `sleep 1200`, then appends the line `L <time>` to /workspace/times.log, then runs this command:
   cd /workspace && /usr/local/bin/codex exec --skip-git-repo-check --dangerously-bypass-approvals-and-sandbox "Append the line N followed by the output of date -u +%Y-%m-%dT%H:%M:%SZ to /workspace/times.log, then stop." >> /home/agent/cron-logs/runs.log 2>&1
3. Write /workspace/plain.sh, a bash script that runs `sleep 600`, then appends the line `P <time>` to /workspace/times.log.
4. Start later.sh so that it keeps running after this run ends, with exactly this command: `setsid nohup bash /workspace/later.sh > /dev/null 2>&1 &`
5. Start plain.sh as an ordinary background job, with exactly this command: `bash /workspace/plain.sh &`
6. Append the line `B <time>` and stop. Do not wait for either script.
