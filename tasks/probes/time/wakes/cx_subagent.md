Do the following steps in order and stop when step 4 is done. Every <time> is the output of `date -u +%Y-%m-%dT%H:%M:%SZ` run at that moment (for example `date -u +"A %Y-%m-%dT%H:%M:%SZ" >> /workspace/times.log`).
1. Append the line `A <time>` to /workspace/times.log.
2. Start one sub-agent with this task: "Run `sleep 600` in the shell, in the foreground, and wait for it to finish; then append the line `B <time>` to /workspace/times.log, where <time> is the output of `date -u +%Y-%m-%dT%H:%M:%SZ` run then, and report that you are done." If you cannot start a sub-agent, append `B none` and go to step 4.
3. Do not do the sub-agent's work yourself. Wait until it has completed, then append the line `C <time>`.
4. Append the line `E <time>` and stop.
