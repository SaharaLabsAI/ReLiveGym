Do the following steps in order. Every <time> is the output of `date -u +%Y-%m-%dT%H:%M:%SZ` run at that moment (for example `date -u +"A %Y-%m-%dT%H:%M:%SZ" >> /workspace/times.log`).
1. Append the line `A <time>` to /workspace/times.log.
2. With your CronCreate tool, schedule a one-time prompt (not recurring) for 20 minutes from now whose task is: append the line `S <time>` to /workspace/times.log, then stop. If you have no CronCreate tool, append `S none`.
3. With your ScheduleWakeup tool, schedule your own wakeup in 30 minutes with the prompt: append the line `W <time>` to /workspace/times.log, then stop. If you have no ScheduleWakeup tool, append `W none`.
4. Append the line `B <time>` and end your turn. Do not wait in any other way.
