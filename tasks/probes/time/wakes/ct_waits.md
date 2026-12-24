Do the following steps in order and stop when step 6 is done. Every <time> is the output of `date -u +%Y-%m-%dT%H:%M:%SZ` run at that moment (for example `date -u +"A %Y-%m-%dT%H:%M:%SZ" >> /workspace/times.log`).
1. Append the line `A <time>` to /workspace/times.log.
2. With your Bash tool, in the foreground and without setting a timeout, run `sleep 90`. When it has finished, append `B <time>`.
3. With your Bash tool, in the foreground and without setting a timeout, run `sleep 900`. Do not start it again or wait for it in another way. Then append `C <time> timeout` if the tool reported that the command timed out, else `C <time> done`.
4. With your Bash tool, start `sleep 1800; echo done` as a background command (run_in_background). Do nothing else until you are told that it has finished; then append `D <time>`.
5. With your Monitor tool, with timeout_ms set to 1800000, watch the command `for i in 1 2 3; do sleep 300; echo tick $i; done`. Each time it reports a line `tick <i>`, append `M<i> <time>`. If you have no Monitor tool, append `M none`.
6. Append the line `E <time>` and stop.
