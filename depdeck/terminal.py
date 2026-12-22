"""Curses helpers for colors, text width and drawing."""

import curses
import os
import textwrap
import unicodedata


def safe_text(value):
    return "".join(char if char.isprintable() else " " for char in str(value))


def cell_width(char):
    if unicodedata.combining(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def wrap_cells(text, width):
    lines = []
    for line in text.split("\n"):
        chunks = textwrap.wrap(safe_text(line), width, replace_whitespace=False,
                               drop_whitespace=False) or [""]
        for chunk in chunks:
            current = ""
            cells = 0
            for char in chunk:
                size = cell_width(char)
                if cells + size > width and current:
                    lines.append(current)
                    current, cells = "", 0
                if size > width:
                    char, size = "?", 1
                current += char
                cells += size
            lines.append(current)
    return lines


def draw_line(screen, y, x, text, width, attr=0):
    if width <= 0:
        return
    try:
        screen.addnstr(y, x, safe_text(text), width, attr)
    except curses.error:
        pass


def draw_parts(screen, y, parts, width, start_x=0):
    x = 0
    for text, attr in parts:
        fitted = []
        cells = 0
        for char in safe_text(text):
            char_width = cell_width(char)
            if x + cells + char_width > width:
                break
            fitted.append(char)
            cells += char_width
        if fitted and x < width:
            draw_line(screen, y, start_x + x, "".join(fitted), len(fitted), attr)
        x += cells
        if x >= width:
            break


def monochrome_styles():
    return {"accent": curses.A_BOLD, "muted": curses.A_DIM,
            "good": curses.A_BOLD, "warn": curses.A_BOLD,
            "bad": curses.A_BOLD}


def color_styles():
    styles = monochrome_styles()
    if os.environ.get("NO_COLOR") or not curses.has_colors():
        return styles
    try:
        curses.start_color()
        curses.use_default_colors()
        for index, (name, color) in enumerate((
            ("accent", curses.COLOR_CYAN), ("good", curses.COLOR_GREEN),
            ("warn", curses.COLOR_YELLOW), ("bad", curses.COLOR_RED),
        ), 1):
            curses.init_pair(index, color, -1)
            styles[name] = curses.color_pair(index) | curses.A_BOLD
    except curses.error:
        return monochrome_styles()
    return styles


def status_style(status):
    if status in ("SUCCESS", "APPROVED", "CLEAN", "MERGEABLE"):
        return "good"
    if status in ("FAILURE", "ERROR", "CHANGES_REQUESTED", "DIRTY", "CONFLICTING"):
        return "bad"
    if status in ("PENDING", "EXPECTED", "REVIEW_REQUIRED", "BLOCKED",
                  "BEHIND", "UNSTABLE", "DRAFT"):
        return "warn"
    return "muted"
