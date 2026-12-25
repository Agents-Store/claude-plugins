#!/usr/bin/env python3
"""A small demo full-screen program for the live checks of stack-deep-qa: the CLEAN member of the pair (Python curses).

A menu of three lines. `j` / `k` (or the arrow keys) move the mark, Enter shows the line's text, `q` leaves with exit 0. Nothing else is printed to the terminal. Demo data only.
"""
import curses

ITEMS = ("Orders", "Customers", "Quit")
DETAIL = {"Orders": "3 open orders (demo)", "Customers": "2 customers (demo)", "Quit": "press q to leave"}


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
        if key in (ord("j"), curses.KEY_DOWN):
            mark = (mark + 1) % len(ITEMS)
        elif key in (ord("k"), curses.KEY_UP):
            mark = (mark - 1) % len(ITEMS)
        elif key in (10, 13, curses.KEY_ENTER):
            shown = DETAIL[ITEMS[mark]]


if __name__ == "__main__":
    curses.wrapper(run)
