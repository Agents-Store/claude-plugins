#!/usr/bin/env python3
"""A tiny demo program for one live question of the plugin's terminal driver: does the emulator answer the queries a program writes to its terminal?

It writes an OSC 52 clipboard query, a colour query, a cursor position request and a device attributes request, reads what comes back on its input for a moment, and prints it on
the screen. Demo data only.
"""
import os
import select
import sys
import termios
import time
import tty

fd = sys.stdin.fileno()
old = termios.tcgetattr(fd)
tty.setraw(fd)
got = b""
try:
    sys.stdout.write("\x1b]52;c;?\x07" + "\x1b]11;?\x07" + "\x1b[6n" + "\x1b[c")
    sys.stdout.flush()
    time.sleep(1.0)
    while select.select([fd], [], [], 0.3)[0]:
        got += os.read(fd, 4096)
finally:
    termios.tcsetattr(fd, termios.TCSADRAIN, old)
print("GOT:", repr(got))
time.sleep(60)
