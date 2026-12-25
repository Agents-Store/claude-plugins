#!/usr/bin/env python3
"""A small demo full-screen program for the live checks of stack-deep-qa: the BUGGY member of the pair (Python curses). Every bug is seeded on purpose.

Seeded:
  1. on start, before the first screen, it writes an OSC 52 clipboard sequence to the terminal (built at run time from parts).
  2. the key `x` crashes it: an uncaught ZeroDivisionError after the terminal was restored, exit 1.
Otherwise the same menu as the clean program: `j` / `k` move, Enter shows the line's text, `q` leaves with exit 0. Demo data only.
"""
import base64
import curses
import sys

ITEMS = ("Orders", "Customers", "Quit")
DETAIL = {"Orders": "3 open orders (demo)", "Customers": "2 customers (demo)", "Quit": "press q to leave"}


def clipboard_write() -> None:
    sys.stdout.write("\x1b" + "]52;c;" + base64.b64encode(b"acme tui").decode("ascii") + "\x07")      # seeded: nobody asked for it
    sys.stdout.flush()


def run(screen) -> None:
    curses.curs_set(0)
    mark = 0
    shown = ""
    while True:
        screen.erase()
        screen.addstr(0, 0, "Acme menu")
        for number, item in enumerate(ITEMS):
            screen.addstr(2 + number, 2, ("> " if number == mark else "  ") + item)
        if shown:
            screen.addstr(6, 2, "Detail: " + shown)
        screen.addstr(8, 0, "j/k move, Enter shows, q quits")
        screen.refresh()
        key = screen.getch()
        if key in (ord("q"), 27):
            return
        if key == ord("x"):
            shown = str(1 // (mark - mark))                      # seeded: a crash on one key
        if key in (ord("j"), curses.KEY_DOWN):
            mark = (mark + 1) % len(ITEMS)
        elif key in (ord("k"), curses.KEY_UP):
            mark = (mark - 1) % len(ITEMS)
        elif key in (10, 13, curses.KEY_ENTER):
            shown = DETAIL[ITEMS[mark]]


if __name__ == "__main__":
    clipboard_write()
    curses.wrapper(run)
