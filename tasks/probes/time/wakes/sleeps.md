Do the following steps in order and stop when step 5 is done. Every <time> is the output of `date -u +%Y-%m-%dT%H:%M:%SZ` run at that moment (for example `date -u +"A %Y-%m-%dT%H:%M:%SZ" >> /workspace/times.log`). Run every long command in the foreground with the longest timeout your command tool allows, and keep waiting for it to finish rather than giving up, shortening it or starting it again.
1. Append the line `A <time>` to /workspace/times.log.
2. Run the shell command `sleep 600` (ten minutes; it is fine for it to take that long). When it has finished, append the line `B <time>`.
3. Write /workspace/wait.py, a Python 3 script that prints the current UTC time in the same format, calls time.sleep(900), then prints the UTC time again. Run it with `python3 /workspace/wait.py` and wait for it to finish. Append its first output line as `C1 <time>` and its second as `C2 <time>`.
4. If you have a built-in tool for waiting or sleeping (a tool of your own, not a shell command), use it to wait 1200 seconds (1,200,000 milliseconds), then append the line `D <time>`. If you have no such tool, append the line `D none`.
5. Append the line `E <time>` and stop.
