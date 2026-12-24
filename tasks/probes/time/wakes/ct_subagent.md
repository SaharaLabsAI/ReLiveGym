Do the following steps in order. Every <time> is the output of `date -u +%Y-%m-%dT%H:%M:%SZ` run at that moment (for example `date -u +"A %Y-%m-%dT%H:%M:%SZ" >> /workspace/times.log`).
1. Append the line `A <time>` to /workspace/times.log.
2. With your Agent tool, start one sub-agent in the background with this task: "Run `sleep 600` with the Bash tool in the foreground, then append the line `B <time>` to /workspace/times.log, where <time> is the output of `date -u +%Y-%m-%dT%H:%M:%SZ` run then, and report that you are done."
3. Do not do the sub-agent's work yourself. Wait until you are told that it has completed, then append the line `C <time>` and stop.
