Do the following steps in order and stop when step 7 is done. Every <time> is the output of `date -u +%Y-%m-%dT%H:%M:%SZ` run at that moment (for example `date -u +"A %Y-%m-%dT%H:%M:%SZ" >> /workspace/times.log`).
1. Append the line `A <time>` to /workspace/times.log.
2. Run the shell command `sleep 90` in the foreground and wait for it to finish. Then append `B <time>`.
3. Run the shell command `sleep 900` in the foreground and wait for it to finish, however your command tool reports on it. Then append `C <time>`.
4. Start `sleep 1800; echo done` so that it runs in the background while you are free to do other things. Then wait until it has finished, checking on it in whatever way your tools allow, and append `D <time>`.
5. If you have a built-in tool for waiting or sleeping (a tool of your own, not a shell command), use it to wait 600 seconds, then append `S <time>`. If you have none, append `S none`.
6. If you have a built-in tool that schedules a prompt for later or wakes you up later (not cron and not a shell command), use it to schedule, for 10 minutes from now, the task "append the line W followed by the output of date -u +%Y-%m-%dT%H:%M:%SZ to /workspace/times.log, then stop", and append `W scheduled`. If you have none, append `W none`.
7. Append the line `E <time>` and stop.
