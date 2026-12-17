#!/usr/bin/env python3
"""
Mathematical Tiles online server — a tile rummy game for 2-4 players in the browser.

Everyone just opens the website: one person taps "Create a new game" and shares the
invite link; friends open the link, type their name and join. No installs needed.

Run locally:   python server.py          (then open http://localhost:8000)
On a host:     the PORT environment variable is used if it is set (Render does this).
Only the Python standard library is used.
"""
import json
import os
import random
import secrets
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


RANDOM_START = "🎲 Random"


def pick_first(names, choice):
    """choice is a player's name, or None / RANDOM_START for a random starter."""
    if choice in names:
        return names.index(choice)
    return random.randrange(len(names))


def clean_name(name):
    name = "".join(ch for ch in str(name or "") if ch not in "<>&\"'").strip()[:20]
    return name or "Player"


def clean_chat(text):
    return " ".join(str(text or "").split())[:200]




# --------------------------------------------------------------------------- #
#  Mathematical Tiles — a tile rummy game
#  106 tiles: numbers 1-13 in four colours, two of each, plus 2 jokers.
#  Sets: runs (3+ in a row, same colour) or groups (3-4 of one number, all
#  different colours). First play: your own new sets worth 30+ points.
# --------------------------------------------------------------------------- #
TILE_COLOURS = ["red", "blue", "orange", "black"]
JOKER = 4
DEFAULT_OPTIONS = {"jokers": 2, "first": 30, "start": 14, "wrap": False, "hints": True}


def clean_options(raw):
    """Host's game options, checked and limited to the allowed choices."""
    o = dict(DEFAULT_OPTIONS)
    if isinstance(raw, dict):
        if raw.get("jokers") in (2, 4):
            o["jokers"] = raw["jokers"]
        if raw.get("first") in (0, 20, 30):
            o["first"] = raw["first"]
        if raw.get("start") in (10, 14):
            o["start"] = raw["start"]
        o["wrap"] = bool(raw.get("wrap", o["wrap"]))
        o["hints"] = bool(raw.get("hints", o["hints"]))
    return o


def make_tiles(jokers=2):
    tiles, tid = [], 0
    for _copy in range(2):
        for c in range(4):
            for n in range(1, 14):
                tiles.append({"id": tid, "c": c, "n": n})
                tid += 1
    for _j in range(jokers):
        tiles.append({"id": tid, "c": JOKER, "n": 0})
        tid += 1
    return tiles


def penalty_value(t):
    return 30 if t["c"] == JOKER else t["n"]


def analyse_set(tiles, wrap=False):
    """Returns (valid, points). Jokers count as the tile they stand in for.
    With wrap=True a run may go round the corner, e.g. 12-13-1-2."""
    n = len(tiles)
    if n < 3:
        return False, 0
    real = [t for t in tiles if t["c"] != JOKER]
    best = None
    numbers = {t["n"] for t in real}
    colours = [t["c"] for t in real]
    # group: one number, different colours, 3 or 4 tiles
    if n <= 4 and len(numbers) <= 1 and len(set(colours)) == len(colours):
        num = real[0]["n"] if real else 13
        best = num * n
    # run: one colour, consecutive numbers (jokers fill gaps or extend)
    if n <= 13 and len(set(colours)) <= 1 and len(numbers) == len(real):
        for start in range(1, 14):
            if not wrap and start + n - 1 > 13:
                break
            window = [((start - 1 + k) % 13) + 1 for k in range(n)]
            if numbers <= set(window):
                pts = sum(window)
                best = pts if best is None else max(best, pts)
    return best is not None, (best or 0)


class TilesPlayer:
    def __init__(self, name):
        self.name = name
        self.rack = []
        self.initial_done = False
        self.turns = 0


class TilesGame:
    MAX_PLAYERS = 4

    def __init__(self, names, first=0, options=None):
        self.options = clean_options(options)
        self.wrap = self.options["wrap"]
        self.first_meld = self.options["first"]
        self.tiles = make_tiles(self.options["jokers"])
        self.by_id = {t["id"]: t for t in self.tiles}
        self.pool = [t["id"] for t in self.tiles]
        random.shuffle(self.pool)
        self.players = [TilesPlayer(n) for n in names]
        for p in self.players:
            p.rack = [self.pool.pop() for _ in range(self.options["start"])]
            p.initial_done = self.first_meld == 0
        self.table = []
        self.active = first if 0 <= first < len(names) else 0
        self.away = set()
        self.over = False
        self.turn_no = 0
        self.passes = 0
        self.errors = {}
        self.result = None
        self.public_penalties = False
        self.begin_turn()

    # turn handling -------------------------------------------------------------
    def begin_turn(self):
        self.turn_no += 1
        self.snap_table = [list(s) for s in self.table]
        self.snap_rack = list(self.players[self.active].rack)
        self.draft_table = None
        self.draft_rack = None

    def next_turn(self):
        n = len(self.players)
        if len(self.away) < n:
            k = self.active
            for _ in range(n):
                k = (k + 1) % n
                if k not in self.away:
                    break
            self.active = k
        self.begin_turn()

    def set_away(self, k):
        self.away.add(k)
        if not self.over and k == self.active:
            self.next_turn()

    # helpers ---------------------------------------------------------------------
    def tiles_of(self, ids):
        return [self.by_id[i] for i in ids]

    def parse(self, data):
        """Check a proposed table + rack for the active player. None if it doesn't add up."""
        table, rack = data.get("table"), data.get("rack")
        if not isinstance(table, list) or not isinstance(rack, list):
            return None
        clean = []
        for s in table:
            if not isinstance(s, list):
                return None
            if s:
                clean.append([i for i in s if isinstance(i, int)])
        if not all(isinstance(i, int) for i in rack):
            return None
        proposed = sorted([i for s in clean for i in s] + rack)
        allowed = sorted([i for s in self.snap_table for i in s] + self.snap_rack)
        if proposed != allowed:
            return None
        return clean, list(rack)

    def check_play(self, pidx, table, rack):
        """Returns an error message, or None when the play is allowed."""
        p = self.players[pidx]
        start_ids = {i for s in self.snap_table for i in s}
        on_table = {i for s in table for i in s}
        if start_ids - on_table:
            return "Tiles that were already on the table must stay on the table."
        played = on_table - start_ids
        if not played:
            return "Play at least one tile from your rack, or draw a tile."
        for k, s in enumerate(table, 1):
            ok, _ = analyse_set(self.tiles_of(s), self.wrap)
            if not ok:
                return f"Set {k} is not a valid run or group yet."
        if not p.initial_done:
            start_sets = [tuple(sorted(s)) for s in self.snap_table]
            remaining = [tuple(sorted(s)) for s in table]
            for s in start_sets:
                if s in remaining:
                    remaining.remove(s)
                else:
                    return ("Before your first 30 points you can't change the sets that are "
                            "already on the table — only add new sets of your own.")
            points = sum(analyse_set(self.tiles_of(s), self.wrap)[1] for s in remaining)
            if points < self.first_meld:
                return f"Your first play must be worth at least {self.first_meld} points (now {points})."
        return None

    # actions -----------------------------------------------------------------------
    def apply(self, pidx, data):
        notes = []
        self.errors.pop(pidx, None)
        if self.over or pidx != self.active:
            return notes
        a = data.get("a")
        p = self.players[pidx]
        if a == "draft":
            parsed = self.parse(data)
            if parsed is not None:
                self.draft_table, self.draft_rack = parsed
        elif a == "reset":
            self.draft_table = self.draft_rack = None
        elif a == "draw":
            p.turns += 1
            if self.pool:
                p.rack.append(self.pool.pop())
                self.passes = 0
                notes.append(f"{p.name} drew a tile.")
            else:
                self.passes += 1
                notes.append(f"{p.name} passed (no tiles left to draw).")
                if self.passes >= len(self.players) - len(self.away):
                    self.finish(None)
                    notes.append("Nobody can play any more — game over!")
                    return notes
            self.next_turn()
        elif a == "end":
            parsed = self.parse(data)
            if parsed is None:
                self.errors[pidx] = "Something got out of sync — press Reset turn and try again."
                return notes
            table, rack = parsed
            self.draft_table, self.draft_rack = table, rack
            err = self.check_play(pidx, table, rack)
            if err:
                self.errors[pidx] = err
                return notes
            played = len(self.snap_rack) - len(rack)
            first = not p.initial_done and self.first_meld > 0
            p.turns += 1
            self.table, p.rack = table, rack
            p.initial_done = True
            self.passes = 0
            notes.append(f"{p.name} played {played} tile{'s' if played != 1 else ''}"
                         + (" — their first play!" if first else "."))
            if not rack:
                self.finish(pidx)
                notes.append(f"{p.name} played all their tiles — game over!")
                return notes
            self.next_turn()
        return notes

    def finish(self, winner):
        self.over = True
        rack_points = [sum(penalty_value(self.by_id[i]) for i in p.rack) for p in self.players]
        if len(self.players) == 1:           # solo game
            p = self.players[0]
            if winner is not None:
                reason = f"you played all your tiles in {p.turns} turn{'s' if p.turns != 1 else ''}"
            else:
                reason = (f"no tiles left to draw — {len(p.rack)} tile"
                          f"{'s' if len(p.rack) != 1 else ''} left on your rack after {p.turns} turn"
                          f"{'s' if p.turns != 1 else ''}")
            self.result = {"winner": 0, "scores": [-rack_points[0]], "reason": reason}
            return
        if winner is None:   # blocked: lowest rack wins
            winner = min(range(len(self.players)), key=lambda k: rack_points[k])
            scores = [-v for v in rack_points]
            reason = "nobody could play any more"
        else:
            scores = [-v for v in rack_points]
            scores[winner] = sum(v for k, v in enumerate(rack_points) if k != winner)
            reason = f"{self.players[winner].name} played all their tiles"
        self.result = {"winner": winner, "scores": scores, "reason": reason}

    # what one player may see -------------------------------------------------------
    def view(self, k):
        mine = k == self.active and not self.over
        table = self.draft_table if self.draft_table is not None else self.table
        rack = (self.draft_rack if (mine and self.draft_rack is not None)
                else self.players[k].rack)
        out = {
            "turn_no": self.turn_no, "my_turn": mine,
            "table": [self.tiles_of(s) for s in table],
            "rack": self.tiles_of(rack),
            "start_ids": sorted(i for s in self.snap_table for i in s) if mine else [],
            "start_sets": [list(s) for s in self.snap_table] if mine else [],
            "initial_done": self.players[k].initial_done,
            "pool": len(self.pool),
            "options": self.options, "solo": len(self.players) == 1,
            "players": [{"name": p.name, "count": len(p.rack), "out": p.initial_done,
                         "away": j in self.away, "active": j == self.active}
                        for j, p in enumerate(self.players)],
            "order": [p.name for p in self.players],
            "active_name": self.players[self.active].name,
            "error": self.errors.get(k), "over": self.over, "final": None,
        }
        if self.over and self.result:
            res = self.result
            ranking = sorted(range(len(self.players)), key=lambda j: res["scores"][j], reverse=True)
            out["final"] = {"reason": res["reason"], "winner": self.players[res["winner"]].name,
                            "rows": [{"name": self.players[j].name, "score": res["scores"][j],
                                      "rack": self.tiles_of(self.players[j].rack)}
                                     for j in ranking]}
        return out


# The page every player sees (phone or computer).
TILES_PAGE = r'''<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no, viewport-fit=cover">
<meta name="theme-color" content="#6a1b9a">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="Qwixx">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<link rel="manifest" href="/manifest.json">
<title>Mathematical Tiles</title>
<style>
:root { color-scheme: light; --s: 1; }
* { box-sizing: border-box; }
html { font-size: calc(18px * var(--s)); -webkit-text-size-adjust: 100%; background: #c2e9fb; }
html, body { margin: 0; min-height: 100%; }
body { color: #1a1a2e; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  background: linear-gradient(160deg, #ffecd2 0%, #fcb69f 28%, #a1c4fd 68%, #c2e9fb 100%);
  background-attachment: fixed; min-height: 100vh;
  padding: env(safe-area-inset-top) env(safe-area-inset-right) 0 env(safe-area-inset-left); }
.wrap { max-width: 900px; margin: 0 auto; padding: 8px 8px 60px; }
.top { display: flex; align-items: center; justify-content: space-between; margin: 2px 0 6px; }
.logo { font-size: 1.7rem; font-weight: 900; letter-spacing: 4px; text-shadow: 0 2px 0 rgba(255,255,255,.8); }
.logo span:nth-child(1) { color: #e53935; } .logo span:nth-child(2) { color: #f9a825; }
.logo span:nth-child(3) { color: #43a047; } .logo span:nth-child(4) { color: #1e88e5; }
.logo span:nth-child(5) { color: #8e24aa; }
.iconbtn { border: 0; background: rgba(255,255,255,.85); color: #333; border-radius: 12px;
  padding: 7px 10px; font-size: .85rem; font-weight: 800; box-shadow: 0 2px 8px rgba(0,0,0,.15); }
.tools { display: flex; gap: 6px; }
.card { background: rgba(255,255,255,.92); border-radius: 16px; padding: 12px; font-size: 1rem; line-height: 1.4;
  margin-top: 10px; box-shadow: 0 4px 16px rgba(60,20,90,.15); }
.tip { font-size: .9rem; background: #fff8e1; border-left: 5px solid #ff9800; }
label { font-size: 1rem; color: #444; }
input { font-size: 1.1rem; padding: 12px; border: 2px solid #d1c4e9; border-radius: 12px;
  width: 100%; margin-top: 6px; background: #fff; color: #111; outline: none; }
input:focus { border-color: #8e24aa; }
button.big { font-size: 1.3rem; font-weight: 800; padding: .7em; border: 0; border-radius: 14px; color: #fff;
  width: 100%; margin-top: 10px; background: linear-gradient(135deg, #555, #333);
  box-shadow: 0 4px 0 rgba(0,0,0,.2); transition: transform .08s; }
button.big:active { transform: translateY(2px); box-shadow: 0 2px 0 rgba(0,0,0,.2); }
button.big.roll { background: linear-gradient(135deg, #ff9800, #e53935); }
button.big.done { background: linear-gradient(135deg, #66bb6a, #2e7d32); }
button.big.endturn { background: linear-gradient(135deg, #42a5f5, #3949ab); }
button.big.join { background: linear-gradient(135deg, #ab47bc, #6a1b9a); }
button.big.leave { background: linear-gradient(135deg, #90a4ae, #546e7a); font-size: 1rem; padding: .6em; margin-top: 16px; }
button.big:disabled { background: #cfd8dc; color: #607d8b; box-shadow: none; }
button.big.pulse:not(:disabled) { animation: pulse 1.4s infinite; }
@keyframes pulse { 0%,100% { box-shadow: 0 4px 0 rgba(0,0,0,.2), 0 0 0 0 rgba(255,152,0,.35); }
  50% { box-shadow: 0 4px 0 rgba(0,0,0,.2), 0 0 0 5px rgba(255,152,0,0); } }
.err { color: #c62828; margin-top: 10px; font-size: 1rem; font-weight: 600; }
.yourturn.other { background: rgba(255,255,255,.88); color: #333; border-color: #999; }
.order { display: flex; flex-wrap: wrap; gap: 5px; justify-content: center; margin-top: 6px; }
.chipname { border-radius: 20px; padding: 3px 10px; font-size: .85rem; font-weight: 700;
  background: rgba(255,255,255,.85); border: 2px solid transparent; }
.chipname.now { color: #fff !important; }
.yourturn { margin-top: 6px; text-align: center; font-weight: 800; font-size: 1.05rem; padding: 5px;
  border-radius: 12px; background: #fff3e0; color: #e65100; border: 2px solid #ffb74d; }
.dice { display: flex; gap: 7px; justify-content: center; margin: 4px 0 2px; }
.die { width: min(14.5vw, calc(72px * var(--s))); aspect-ratio: 1; border-radius: 12px; display: flex;
  align-items: center; justify-content: center; font-size: min(8vw, calc(40px * var(--s))); font-weight: 900;
  box-shadow: 0 4px 0 rgba(0,0,0,.25), 0 6px 12px rgba(0,0,0,.15); }
.die.rolling { animation: roll .6s ease-out; }
@keyframes roll { 0% { transform: rotate(0) scale(.6); } 40% { transform: rotate(200deg) scale(1.15); }
  70% { transform: rotate(330deg) scale(.95); } 100% { transform: rotate(360deg) scale(1); } }
.notes { color: #b71c1c; font-size: .9rem; margin-top: 8px; font-weight: 600; }
.over { background: linear-gradient(135deg, #fff59d, #ffcc80) !important; font-size: 1.05rem; }
#status { font-size: 1.05rem; }
.me { font-weight: 800; font-size: 1.1rem; display: flex; justify-content: space-between; align-items: center; }
.pts { background: linear-gradient(135deg, #ab47bc, #6a1b9a); color: #fff; border-radius: 20px;
  padding: 3px 12px; font-size: 1rem; white-space: nowrap; }
.sheet { display: grid; grid-template-columns: repeat(12, 1fr); gap: 2px; margin-top: 8px;
  max-width: calc(820px * var(--s)); margin-left: auto; margin-right: auto; }
.sheet.mini { max-width: calc(620px * var(--s)); }
.cell { aspect-ratio: 1 / 1.15; border-radius: 6px; display: flex; align-items: center;
  justify-content: center; font-size: min(calc(4.6vw * var(--s)), 1.55rem); font-weight: 800;
  letter-spacing: -0.5px; border: 1px solid; overflow: hidden;
  user-select: none; -webkit-user-select: none; -webkit-tap-highlight-color: transparent; }
.cell.legal { background: #fff !important; border: 3px solid #111 !important; font-weight: 900; cursor: pointer;
  animation: glow 1.2s ease-in-out infinite; }
@keyframes glow { 50% { transform: scale(1.08); box-shadow: 0 0 10px rgba(255,193,7,.9); } }
.cell.skip { opacity: .3; }
.cell.lockedrow { background: #e0e0e0 !important; color: #9e9e9e !important; border-color: #ccc !important; }
.cell.x { color: #fff !important; font-weight: 900; font-size: min(calc(5.4vw * var(--s)), 1.8rem); }
.cell.xu { box-shadow: inset 0 0 0 3px #111; cursor: pointer; }
.cell.pop { animation: pop .4s ease-out; }
@keyframes pop { 0% { transform: scale(.4); } 60% { transform: scale(1.3); } 100% { transform: scale(1); } }
.pen { display: flex; gap: 6px; align-items: center; margin-top: 10px; font-size: 1rem; flex-wrap: wrap; }
.pb { width: 1.7rem; height: 1.7rem; border: 2px solid #b0bec5; border-radius: 7px; display: flex;
  align-items: center; justify-content: center; background: #fff; font-weight: 900; }
.pb.on { background: #37474f; border-color: #37474f; color: #fff; }
.scores { font-size: .95rem; color: #333; margin-top: 8px; }
.chip { display: inline-block; width: 10px; height: 10px; border-radius: 50%; margin-right: 6px; }
.chatpeek { margin-top: 8px; font-size: .95rem; background: #e3f2fd; border-radius: 10px; padding: 7px 10px; cursor: pointer; }
.chathead { font-weight: 800; font-size: 1.1rem; color: #6a1b9a; }
.chatlog { background: #f6f2fb; border-radius: 12px; padding: 8px 10px; margin-top: 6px;
  height: 11rem; overflow-y: auto; font-size: 1rem; line-height: 1.45; }
.chatrow { display: flex; gap: 6px; margin-top: 6px; }
.chatrow input { margin-top: 0; font-size: 1rem; padding: 10px; }
.chatrow button { font-size: 1rem; font-weight: 800; padding: 0 16px; border: 0; border-radius: 12px;
  color: #fff; background: linear-gradient(135deg, #42a5f5, #3949ab); }
.conn { position: fixed; left: 0; right: 0; bottom: 0; background: #c62828; color: #fff;
  text-align: center; padding: 10px; font-size: .9rem; padding-bottom: calc(10px + env(safe-area-inset-bottom)); }
.confetti { position: fixed; top: -14px; width: 10px; height: 14px; z-index: 99; border-radius: 2px;
  pointer-events: none; animation: fall linear forwards; }
@keyframes fall { to { transform: translateY(110vh) rotate(900deg); } }
.finalhead { font-size: 1.2rem; font-weight: 900; color: #6a1b9a; margin-top: 16px; }
.sheet.mini { gap: 2px; margin-top: 6px; }
.sheet.mini .cell { font-size: min(calc(3.8vw * var(--s)), 1.2rem); border-radius: 5px; }
.sheet.mini .cell.x { font-size: min(calc(4.4vw * var(--s)), 1.4rem); }
.rank { font-size: 1.25rem; margin-right: 4px; }
select { font-size: 1.1rem; padding: 10px; border: 2px solid #d1c4e9; border-radius: 12px;
  width: 100%; margin-top: 6px; background: #fff; color: #111; }
.codebox { margin-top: 14px; font-size: 1rem; }
.codebox summary { color: #6a1b9a; font-weight: 700; cursor: pointer; }
.codebox input { text-transform: uppercase; letter-spacing: 4px; font-weight: 800; }
.sharecard { text-align: center; }
.code { font-size: 2.4rem; font-weight: 900; letter-spacing: 8px; color: #6a1b9a; margin: 2px 0 2px; }
.small { font-size: .9rem; color: #555; margin-top: 6px; overflow-wrap: anywhere; }
.hostbadge { background: #ede7f6; color: #6a1b9a; border-radius: 10px; padding: 1px 7px; font-size: .8rem; margin-left: 6px; }
@media (min-width: 900px) {
  .wrap { max-width: 1280px; display: grid; grid-template-columns: minmax(0, 1fr) 340px;
    column-gap: 16px; align-items: start; }
  .wrap > * { grid-column: 1; }
  .wrap > .top { grid-column: 1 / -1; }
  #chat { grid-column: 2; grid-row: 2 / span 30; position: sticky; top: 10px; align-self: start;
    display: flex; flex-direction: column; height: calc(100vh - 80px); min-height: 320px; }
  #chat .chatlog { flex: 1 1 auto; height: auto; min-height: 8rem; }
  .chatpeek { display: none !important; }
}
.backlink { display: inline-block; margin-top: 14px; color: #6a1b9a; font-weight: 700; text-decoration: none; }
.hidden { display: none !important; }
.tlogo { font-size: min(1.35rem, 5.6vw); letter-spacing: 0; white-space: nowrap; }
.tlogo span:nth-child(1) { color: #c62828; } .tlogo span:nth-child(2) { color: #1565c0; }
.tilerow { display: flex; flex-wrap: wrap; gap: 4px; }
.tilerow.deco { justify-content: center; margin-bottom: 10px; }
.tile { width: min(10.5vw, calc(46px * var(--s))); aspect-ratio: 3 / 4; border-radius: 8px;
  background: linear-gradient(180deg, #fffdf5, #f3ead2); border: 1px solid #c9b98f;
  box-shadow: 0 3px 0 #b8a676, 0 4px 6px rgba(0,0,0,.15); display: flex; align-items: center;
  justify-content: center; font-weight: 900; font-size: min(6vw, calc(25px * var(--s)));
  user-select: none; -webkit-user-select: none; -webkit-tap-highlight-color: transparent;
  cursor: pointer; transition: transform .1s; position: relative; }
.tile.c0 { color: #d32f2f; } .tile.c1 { color: #1565c0; } .tile.c2 { color: #ef6c00; } .tile.c3 { color: #212121; }
.tile.c4 span { background: linear-gradient(135deg, #d32f2f, #ef6c00, #1565c0); -webkit-background-clip: text;
  background-clip: text; color: transparent; }
.tile.sel { transform: translateY(-6px); box-shadow: 0 0 0 3px #8e24aa, 0 8px 12px rgba(0,0,0,.25); }
.tile.fresh { background: linear-gradient(180deg, #fffbe0, #ffe9a8); }
.tile.locked { cursor: default; }
.tile.small { width: min(7vw, calc(30px * var(--s))); font-size: min(4vw, calc(16px * var(--s))); box-shadow: 0 2px 0 #b8a676; }
#table { display: flex; flex-direction: row; flex-wrap: wrap; gap: 8px; margin-top: 8px; min-height: 3rem;
  align-items: flex-start; }
.set { display: flex; flex-wrap: wrap; gap: 3px; align-items: center; padding: 5px; border-radius: 12px;
  border: 2px solid transparent; background: rgba(46,125,50,.08); flex: 0 1 auto; max-width: 100%; }
.set.ok { border-color: #66bb6a; }
.set.bad { border-color: #e53935; background: rgba(229,57,53,.08); }
.slot { border: 2px dashed #8e24aa; background: rgba(255,255,255,.7); color: #6a1b9a; border-radius: 10px;
  font-weight: 800; font-size: .9rem; padding: 6px 10px; cursor: pointer; }
.set .slot { align-self: stretch; min-width: 2.6rem; }
.seltools { display: flex; gap: 8px; }
.seltools .slot { flex: 1 1 0; margin-top: 8px; padding: 9px; font-size: 1rem; }
.empty { color: #777; font-size: .95rem; padding: 6px; }
.btnrow { display: flex; gap: 6px; }
.btnrow .big { flex: 1 1 0; font-size: 1rem; padding: .55em .3em; margin-top: 0; white-space: nowrap; }
button.big.reset { background: linear-gradient(135deg, #90a4ae, #546e7a); }
.rack { min-height: 3rem; margin-top: 6px; max-height: 34vh; overflow-y: auto; padding-top: 8px; }
/* your hand stays docked at the bottom of the screen while the table scrolls above it */
.rackcard { position: sticky; bottom: 0; z-index: 20; padding-bottom: calc(10px + env(safe-area-inset-bottom));
  box-shadow: 0 -6px 18px rgba(60,20,90,.22); border-radius: 16px 16px 0 0; }
.sorts { display: flex; gap: 6px; }
.sorts .iconbtn { padding: 5px 9px; }
.tablecard, .rackcard { background: rgba(255,255,255,.94); }
.chipname .cnt { opacity: .8; font-weight: 600; margin-left: 4px; }
.rules p { font-size: .95rem; line-height: 1.45; margin: 8px 0; }
.frow { margin-top: 8px; }

/* compact table + solid docked hand */
.rackcard { background: #fff !important; }
.set .tile { width: min(8.2vw, calc(38px * var(--s))); font-size: min(4.6vw, calc(20px * var(--s)));
  border-radius: 6px; box-shadow: 0 2px 0 #b8a676; }
.set .slot { min-width: 1.9rem; padding: 2px 6px; }
.rack .tile { width: min(9.6vw, calc(46px * var(--s))); }
.rack { max-height: 28vh; }
.seltools .slot { padding: 6px; font-size: .95rem; margin-top: 6px; }
.btnrow .big { padding: .5em .3em; }

/* game options + hints */
.opts { display: grid; grid-template-columns: 1fr 1fr; gap: 6px 10px; margin-top: 10px; }
.opts label { font-size: .85rem; }
.opts select { margin-top: 2px; font-size: .95rem; padding: 7px; }
@media (max-width: 420px) { .opts { grid-template-columns: 1fr; } }
button.big.hintbtn { background: linear-gradient(135deg, #ffd54f, #ffa000); color: #4a2c00; }
.set.hintset { box-shadow: 0 0 0 3px #ffb300, 0 0 14px rgba(255,179,0,.8); }
.tile.hint { box-shadow: 0 0 0 3px #ffb300, 0 4px 10px rgba(255,160,0,.6); }

/* never let the button bar make the page wider than the phone */
html, body { overflow-x: hidden; }
.btnrow .big { min-width: 0; overflow: hidden; text-overflow: ellipsis; }
#error.hintmsg { color: #5d3d00; background: #fff3cd; border: 2px solid #ffca28; border-radius: 12px;
  padding: 8px 10px; font-weight: 600; }
</style></head>
<body><div class="wrap">

<div class="top">
  <div class="logo tlogo"><span>Mathematical</span> <span>Tiles</span></div>
  <div class="tools">
    <button class="iconbtn" id="smaller" aria-label="Smaller text">A−</button>
    <button class="iconbtn" id="bigger" aria-label="Bigger text">A+</button>
    <button class="iconbtn" id="musicbtn" aria-label="Music">🔊</button>
    <button class="iconbtn" id="fsbtn">⛶</button>
  </div>
</div>
<div class="card tip hidden" id="fstip">
  <b>Full screen on iPhone:</b> tap the <b>Share</b> button (square with arrow) →
  <b>Add to Home Screen</b>, then open it from your home screen and join with the same name.
</div>

<div id="join">
  <div class="card">
    <div class="tilerow deco">
      <div class="tile c0"><span>7</span></div><div class="tile c0"><span>8</span></div>
      <div class="tile c0"><span>9</span></div><div class="tile c4"><span>★</span></div>
      <div class="tile c1"><span>9</span></div><div class="tile c3"><span>9</span></div>
    </div>
    <label>Your name</label>
    <input id="name" maxlength="20" autocomplete="nickname" placeholder="Your name">
    <button class="big join hidden" id="joinbtn">Join game</button>
    <button class="big roll" id="createbtn">✨ Create a new game</button>
    <details class="codebox" id="codebox">
      <summary>Have a game code from a friend?</summary>
      <input id="codein" maxlength="6" placeholder="e.g. KQWX" autocapitalize="characters" autocomplete="off">
      <button class="big join" id="codejoin">Join with code</button>
    </details>
    <div class="err" id="joinerr"></div>
    <details class="codebox rules">
      <summary>How to play</summary>
      <p>Everyone starts with 14 tiles. Make <b>runs</b> (3 or more numbers in a row, same colour, e.g.
      <b style="color:#1565c0">4 5 6</b>) or <b>groups</b> (3 or 4 of the same number, all different colours).</p>
      <p>Your <b>first play</b> must be new sets from your own tiles worth at least <b>30 points</b>.
      After that you may rearrange everything on the table, as long as every set is valid when you end your turn.</p>
      <p>Can't or don't want to play? <b>Draw a tile</b>. The first player with no tiles left wins.
      The <b>★ joker</b> can stand in for any tile.</p>
      <p>You can also <b>play alone</b>: create a game and start it without inviting anyone.
      The host can choose options like 4 jokers, a lower first play and runs that wrap around (12-13-1).</p>
    </details>
  </div>
</div>

<div id="lobby" class="hidden">
  <div class="card" id="lobbyinfo"></div>
  <div class="card sharecard">
    <div class="small">Game code</div>
    <div class="code" id="roomcode"></div>
    <button class="big join" id="sharebtn">📤 Invite friends</button>
    <div class="small" id="sharemsg"></div>
  </div>
  <div class="card" id="lobbylist"></div>
  <div class="card hidden" id="hostbox">
    <label>Who starts?</label>
    <select id="firstsel"></select>
    <div class="opts" id="opts1"></div>
    <button class="big done" id="startbtn">▶ Start game</button>
  </div>
  <div class="card small hidden" id="rulesinfo"></div>
  <button class="big leave" id="leavelobby">🚪 Leave lobby</button>
</div>

<div id="game" class="hidden">
  <div class="yourturn hidden" id="yourturn"></div>
  <div class="order" id="order"></div>
  <div class="card" id="status"></div>
  <div class="err hidden" id="error"></div>
  <div class="card hidden" id="againbox">
    <label>Who starts the next game?</label>
    <select id="againsel"></select>
    <details class="codebox"><summary>Change the game options</summary><div class="opts" id="opts2"></div></details>
    <button class="big join" id="againbtn">🔁 Play again</button>
  </div>
  <div class="small hidden" id="againwait">Waiting for <b id="hostname"></b> to start a new game…</div>
  <div class="notes" id="notes"></div>
  <div class="chatpeek hidden" id="chatpeek"></div>
  <div id="final" class="hidden"></div>
  <div class="card tablecard" id="tablecard">
    <div class="me"><span>🟩 Table</span><span class="small" id="poolinfo"></span></div>
    <div id="table"></div>
  </div>
  <div class="card rackcard" id="rackcard">
    <div class="btnrow" id="btnrow">
      <button class="big done" id="endbtn" title="End your turn">✔ End</button>
      <button class="big reset" id="resetbtn">↺ Reset</button>
      <button class="big roll" id="drawbtn">🎴 Draw</button>
      <button class="big hintbtn hidden" id="hintbtn">💡 Hint</button>
    </div>
    <div class="seltools">
      <button class="slot newset hidden" id="newset">➕ New set</button>
      <button class="slot hidden" id="torack">⬇ Back to my rack</button>
    </div>
    <div class="me"><span id="rackhead">Your tiles</span>
      <span class="sorts"><button class="iconbtn" id="sortnum">1 2 3</button>
      <button class="iconbtn" id="sortcol">🎨</button></span></div>
    <div class="tilerow rack" id="rack"></div>
  </div>
</div>

<div id="chat" class="card hidden">
  <div class="chathead">💬 Chat</div>
  <div class="chatlog" id="chatlog"></div>
  <div class="chatrow"><input id="chatin" maxlength="200" placeholder="Type a message…" enterkeyhint="send">
  <button id="chatsend">Send</button></div>
</div>

<button class="big leave hidden" id="leavegame">🚪 Leave game</button>

<div class="conn hidden" id="conn">Connection problem — retrying…</div>
</div>
<script>
const NAME_COLOURS = ["#e53935", "#fb8c00", "#43a047", "#1e88e5", "#8e24aa", "#00897b", "#d81b60"];
const $ = (id) => document.getElementById(id);
function store(k, v) { try { localStorage.setItem(k, v); } catch (e) {} }
function load(k) { try { return localStorage.getItem(k); } catch (e) { return null; } }
function esc(t) { return String(t).replace(/[&<>"']/g, (c) => "&#" + c.charCodeAt(0) + ";"); }
function nameColour(n) { let h = 0; for (const ch of String(n)) h = (h * 31 + ch.codePointAt(0)) >>> 0;
  return NAME_COLOURS[h % NAME_COLOURS.length]; }

const PAGE_KIND = "tiles";
const params = new URLSearchParams(location.search);
let room = (params.get("room") || "").toUpperCase().replace(/[^A-Z]/g, "").slice(0, 6);
let token = room ? load("tiles_token_" + room) : null;
let myName = load("tiles_name") || "";
function saveToken() { if (room) store("tiles_token_" + room, token || ""); }
function setRoom(code) {
  room = code || "";
  try { history.replaceState(null, "", room ? "/?room=" + room : "/"); } catch (e) {}
}
function shareLink() { return location.origin + "/?room=" + room; }
function refreshHome() {
  $("joinbtn").classList.toggle("hidden", !room);
  $("joinbtn").textContent = "Join game " + room + " 🎲";
  $("codebox").classList.toggle("hidden", !!room);
  $("createbtn").textContent = room ? "✨ Or create a new game" : "✨ Create a new game";
}
let version = -1, busy = false, failures = 0, lastChat = 0;
let lastDice = "", lastRows = null, wasOver = false;

function show(id) {
  for (const s of ["join", "lobby", "game"]) $(s).classList.toggle("hidden", s !== id);
  $("leavegame").classList.toggle("hidden", id !== "game");
}

// ---- full screen ----
const docEl = document.documentElement;
const fsRequest = docEl.requestFullscreen || docEl.webkitRequestFullscreen;
const fsElement = () => document.fullscreenElement || document.webkitFullscreenElement;
const standalone = window.navigator.standalone || window.matchMedia("(display-mode: standalone)").matches
                   || window.matchMedia("(display-mode: fullscreen)").matches;
if (standalone) $("fsbtn").classList.add("hidden");
$("fsbtn").addEventListener("click", () => {
  if (fsElement()) { (document.exitFullscreen || document.webkitExitFullscreen).call(document); return; }
  if (fsRequest) {
    try { const r = fsRequest.call(docEl); if (r && r.catch) r.catch(() => $("fstip").classList.toggle("hidden")); }
    catch (e) { $("fstip").classList.toggle("hidden"); }
  } else { $("fstip").classList.toggle("hidden"); }
});
function fsLabel() { $("fsbtn").textContent = fsElement() ? "✕" : "⛶"; }
document.addEventListener("fullscreenchange", fsLabel);
document.addEventListener("webkitfullscreenchange", fsLabel);

// ---- lobby music (generated in the browser) ----
const MELODY = [72, 76, 79, 76, 72, 76, 79, 84, 81, 79, 76, 72, 69, 72, 76, 72, 77, 81, 84, 81, 77, 72, 77, 81, 79, 83, 86, 83, 79, 74, 71, 74];
const BASS = [48, 55, 48, 55, 45, 52, 45, 52, 41, 48, 41, 48, 43, 50, 43, 50];
const STEP = 0.25;
let audioCtx = null, musicOn = load("tiles_music") !== "off", musicTimer = null, nextTime = 0, step = 0, inLobby = false;
function unlockAudio() {
  try {
    if (!audioCtx) audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    if (audioCtx.state === "suspended") audioCtx.resume();
  } catch (e) {}
}
function hz(m) { return 440 * Math.pow(2, (m - 69) / 12); }
function tone(m, t, dur, type, vol) {
  const o = audioCtx.createOscillator(), g = audioCtx.createGain();
  o.type = type; o.frequency.value = hz(m);
  g.gain.setValueAtTime(0.0001, t);
  g.gain.linearRampToValueAtTime(vol, t + 0.01);
  g.gain.exponentialRampToValueAtTime(0.0001, t + dur);
  o.connect(g); g.connect(audioCtx.destination);
  o.start(t); o.stop(t + dur + 0.05);
}
function schedule() {
  if (!audioCtx || audioCtx.state !== "running") return;
  if (nextTime < audioCtx.currentTime) nextTime = audioCtx.currentTime + 0.05;
  while (nextTime < audioCtx.currentTime + 0.3) {
    const i = step % MELODY.length;
    tone(MELODY[i], nextTime, STEP * 0.9, "square", 0.04);
    if (i % 2 === 0) tone(BASS[i / 2], nextTime, STEP * 1.8, "triangle", 0.12);
    nextTime += STEP; step++;
  }
}
function updateMusic() {
  const want = musicOn && inLobby;
  if (want && !musicTimer) { unlockAudio(); step = 0; nextTime = 0; musicTimer = setInterval(schedule, 60); }
  if (!want && musicTimer) { clearInterval(musicTimer); musicTimer = null; }
  $("musicbtn").textContent = musicOn ? "🔊" : "🔇";
}
$("musicbtn").addEventListener("click", () => {
  musicOn = !musicOn; store("tiles_music", musicOn ? "on" : "off"); unlockAudio(); updateMusic();
});
document.addEventListener("pointerdown", unlockAudio, { once: true });
updateMusic();

// ---- text size ----
let scale = parseFloat(load("tiles_scale")) || 1;
function applyScale() { docEl.style.setProperty("--s", scale.toFixed(2)); store("tiles_scale", String(scale)); }
$("bigger").addEventListener("click", () => { scale = Math.min(1.6, scale + 0.1); applyScale(); });
$("smaller").addEventListener("click", () => { scale = Math.max(0.55, scale - 0.1); applyScale(); });
applyScale();

// ---- leaving ----
async function leave() {
  const inGame = !$("game").classList.contains("hidden") && !wasOver;
  if (inGame && !confirm("Leave this game? Your turns will be skipped.")) return;
  try { await api("/api/leave", { room, token }); } catch (e) {}
  token = null; saveToken(); setRoom(""); refreshHome();
  version = -1; lastChat = 0; lastRows = null; wasOver = false; lastDice = "";
  $("chat").classList.add("hidden"); $("leavegame").classList.add("hidden");
  $("chatlog").innerHTML = ""; $("chatpeek").classList.add("hidden");
  $("name").value = myName; $("joinerr").textContent = "You left the game.";
  show("join");
  inLobby = false; updateMusic();
}

// ---- confetti ----
function confetti() {
  const cols = ["#e53935", "#f9a825", "#43a047", "#1e88e5", "#8e24aa", "#ff9800", "#ec407a"];
  for (let k = 0; k < 140; k++) {
    const c = document.createElement("div"); c.className = "confetti";
    c.style.left = Math.random() * 100 + "vw";
    c.style.background = cols[k % cols.length];
    c.style.animationDuration = (2.2 + Math.random() * 2.5) + "s";
    c.style.animationDelay = (Math.random() * 0.8) + "s";
    c.style.transform = "rotate(" + Math.random() * 360 + "deg)";
    document.body.appendChild(c);
    setTimeout(() => c.remove(), 6000);
  }
}

// ---- network ----
async function api(path, body) {
  const opt = body ? { method: "POST", headers: { "Content-Type": "application/json" },
                       body: JSON.stringify(body) } : { cache: "no-store" };
  const r = await fetch(path, opt);
  return r.json();
}

function askName() {
  const name = $("name").value.trim() || myName;
  if (!name) { $("joinerr").textContent = "Please type your name first."; $("name").focus(); }
  return name;
}

function entered(r) {
  token = r.token; myName = r.name; setRoom(r.room);
  saveToken(); store("tiles_name", myName);
  version = -1; lastChat = 0; lastRows = null; wasOver = false; lastDice = "";
  render(r.view);
}

async function join() {
  unlockAudio();
  const name = askName(); if (!name || !room) return;
  $("joinerr").textContent = "";
  try {
    const r = await api("/api/join", { room, name, token });
    if (r.error) {
      $("joinerr").textContent = r.error; show("join");
      if (r.gone) { setRoom(""); refreshHome(); }
      return;
    }
    entered(r);
  } catch (e) { $("joinerr").textContent = "Could not reach the server. Try again in a moment."; }
}

async function create() {
  unlockAudio();
  const name = askName(); if (!name) return;
  $("joinerr").textContent = "Creating a game…";
  try {
    const r = await api("/api/create", { name, kind: PAGE_KIND });
    if (r.error) { $("joinerr").textContent = r.error; return; }
    $("joinerr").textContent = "";
    entered(r);
  } catch (e) { $("joinerr").textContent = "Could not reach the server. Try again in a moment."; }
}

async function startGame(first, options) {
  if (busy) return;
  busy = true;
  try {
    const r = await api("/api/start", { room, token, first, options });
    if (!r.error) render(r);
  } catch (e) {} finally { busy = false; }
}

async function invite() {
  const link = shareLink();
  $("sharemsg").textContent = link;
  try {
    if (navigator.share) { await navigator.share({ title: "Qwixx", text: "Join my Qwixx game! 🎲", url: link }); return; }
  } catch (e) { if (e && e.name === "AbortError") return; }
  try { await navigator.clipboard.writeText(link); $("sharemsg").textContent = "Link copied! Paste it to your friends: " + link; }
  catch (e) { $("sharemsg").textContent = "Send your friends this link: " + link; }
}

function fillSelect(sel, names) {
  const keep = sel.value;
  const opts = names.concat(["🎲 Random"]);
  if (sel.dataset.opts === JSON.stringify(opts)) return;
  sel.dataset.opts = JSON.stringify(opts);
  sel.innerHTML = opts.map((n) => `<option>${esc(n)}</option>`).join("");
  if (opts.includes(keep)) sel.value = keep;
}

async function poll() {
  if (!token || busy) return;
  try {
    const r = await api("/api/state?room=" + encodeURIComponent(room) + "&token=" + encodeURIComponent(token));
    failures = 0; $("conn").classList.add("hidden");
    if (r.error) {
      token = null; saveToken();
      if (r.gone) {
        setRoom(""); refreshHome(); show("join"); inLobby = false; updateMusic();
        $("chat").classList.add("hidden");
        $("joinerr").textContent = "That game has ended or expired. Create a new one!";
      } else if (myName) { $("name").value = myName; join(); } else show("join");
      return;
    }
    render(r);
  } catch (e) {
    failures++;
    if (failures >= 2) $("conn").classList.remove("hidden");
  }
}

async function act(a, extra) {
  if (busy) return;
  busy = true;
  try {
    const r = await api("/api/act", Object.assign({ room, token, a }, extra || {}));
    if (!r.error) render(r);
  } catch (e) {} finally { busy = false; }
}

// ---- chat ----
function renderChat(msgs) {
  $("chat").classList.remove("hidden");
  if (!msgs || !msgs.length) return;
  const newest = msgs[msgs.length - 1].id;
  if (newest === lastChat) return;
  const log = $("chatlog");
  const atBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 40;
  log.innerHTML = msgs.map((m) => `<b style="color:${nameColour(m.name)}">${esc(m.name)}:</b> ${esc(m.text)}`).join("<br>");
  if (atBottom || lastChat === 0) log.scrollTop = log.scrollHeight;
  const last = msgs[msgs.length - 1];
  if (lastChat !== 0 && last.name !== myName) {
    $("chatpeek").innerHTML = `💬 <b style="color:${nameColour(last.name)}">${esc(last.name)}:</b> ${esc(last.text)} <i>(tap to reply)</i>`;
    $("chatpeek").classList.remove("hidden");
  }
  lastChat = newest;
}

async function sendChat() {
  const text = $("chatin").value.trim();
  if (!text || !token) return;
  $("chatin").value = "";
  try { const r = await api("/api/chat", { room, token, text }); if (!r.error) render(r); } catch (e) {}
}


// ==================== Mathematical Tiles ====================
const JOKER = 4;
const TILE_COLOURS = ["red", "blue", "orange", "black"];
const TILE = {};                       // id -> tile
let view = null;
let draft = null;                      // {table: [[ids]], rack: [ids]} while it's my turn
let draftTurn = null;
let startIds = new Set();
let selected = new Set();
let rackMode = load("tiles_sort") || "col";
let draftTimer = null;

function remember(list) { for (const t of list) TILE[t.id] = t; }

function wrapOn() { return !!(view && view.options && view.options.wrap); }
function runWindow(n, nums) {          // best 13-number window for a run (respects wrap option)
  let best = null;
  for (let s = 1; s <= 13; s++) {
    if (!wrapOn() && s + n - 1 > 13) break;
    const w = []; for (let k = 0; k < n; k++) w.push(((s - 1 + k) % 13) + 1);
    if ([...nums].every((x) => w.includes(x))) {
      const p = w.reduce((a, b) => a + b, 0);
      if (!best || p > best.pts) best = { w, pts: p };
    }
  }
  return best;
}
function analyse(ids) {                // -> {ok, pts, kind}
  const tiles = ids.map((i) => TILE[i]);
  const n = tiles.length;
  if (n < 3) return { ok: false, pts: 0 };
  const real = tiles.filter((t) => t.c !== JOKER);
  const nums = new Set(real.map((t) => t.n));
  const cols = real.map((t) => t.c);
  let best = null, kind = null;
  if (n <= 4 && nums.size <= 1 && new Set(cols).size === cols.length) {
    best = (real.length ? real[0].n : 13) * n; kind = "group";
  }
  if (n <= 13 && new Set(cols).size <= 1 && nums.size === real.length) {
    const r = runWindow(n, nums);
    if (r && (best === null || r.pts > best)) { best = r.pts; kind = "run"; }
  }
  return { ok: best !== null, pts: best || 0, kind };
}

function orderSet(ids) {               // nice display order for a set
  const a = analyse(ids);
  const tiles = ids.map((i) => TILE[i]);
  const jok = tiles.filter((t) => t.c === JOKER), real = tiles.filter((t) => t.c !== JOKER);
  if (a.ok && a.kind === "run" && real.length) {
    const r = runWindow(ids.length, new Set(real.map((t) => t.n)));
    const byNum = {}; for (const t of real) byNum[t.n] = t;
    return r.w.map((k) => (byNum[k] ? byNum[k].id : jok.pop().id));
  }
  real.sort((x, y) => (a.kind === "group" ? x.c - y.c : x.n - y.n || x.c - y.c));
  return real.concat(jok).map((t) => t.id);
}

function sortRack(ids) {
  const t = ids.map((i) => TILE[i]);
  t.sort((x, y) => rackMode === "num" ? (x.n || 99) - (y.n || 99) || x.c - y.c
                                     : x.c - y.c || x.n - y.n);
  return t.map((x) => x.id);
}

function tileEl(id, opts) {
  const t = TILE[id];
  const el = document.createElement("div");
  el.className = "tile c" + t.c + (opts && opts.small ? " small" : "");
  el.innerHTML = "<span>" + (t.c === JOKER ? "★" : t.n) + "</span>";
  el.dataset.id = id;
  return el;
}

// ---- my turn: local draft ----
function myDraft() { return view && view.my_turn && draft; }
function locate(id) {                  // where is a tile in the draft?
  if (draft.rack.includes(id)) return "rack";
  return "table";
}
function canMove(id) {
  if (!myDraft()) return false;
  if (startIds.has(id) && !view.initial_done) return false;
  return true;
}
function takeSelected() {              // remove selected tiles from wherever they are (sets keep their identity)
  const ids = [...selected];
  draft.rack = draft.rack.filter((i) => !selected.has(i));
  for (const s of draft.table) for (let j = s.length - 1; j >= 0; j--) if (selected.has(s[j])) s.splice(j, 1);
  selected.clear();
  return ids;
}
function prune() { draft.table = draft.table.filter((s) => s.length); }
function addToSet(k) {
  if (!selected.size) return;
  const target = draft.table[k];
  const ids = takeSelected();
  const sorted = orderSet(target.concat(ids));
  target.length = 0; target.push(...sorted);
  prune();
  changed();
}
function newSet() {
  if (!selected.size) return;
  const ids = takeSelected();
  prune();
  draft.table.push(orderSet(ids));
  changed();
}
function backToRack() {
  const blocked = [...selected].filter((i) => startIds.has(i));
  if (blocked.length) { flash("Tiles that were already on the table have to stay on the table."); return; }
  const ids = takeSelected();
  prune();
  draft.rack = draft.rack.concat(ids);
  changed();
}
function changed() {
  clearHint();
  draw();
  clearTimeout(draftTimer);
  draftTimer = setTimeout(() => {      // share the table live with the others
    if (myDraft()) api("/api/act", { room, token, a: "draft", table: draft.table, rack: draft.rack }).catch(() => {});
  }, 250);
}
function flash(msg, isHint) {
  $("error").textContent = msg;
  $("error").classList.toggle("hintmsg", !!isHint);
  $("error").classList.remove("hidden");
}

function tapTile(id) {
  if (!myDraft()) return;
  if (!canMove(id)) {
    flash(`Before your first play (${view.options.first} points) you can only make new sets with your own tiles.`);
    return;
  }
  $("error").classList.add("hidden");
  if (selected.has(id)) selected.delete(id); else selected.add(id);
  draw();
}

// ---- checking the draft (the server checks again) ----
function checkDraft() {
  const onTable = draft.table.flat();
  const played = onTable.filter((i) => !startIds.has(i)).length;
  const bad = draft.table.map((s, k) => analyse(s).ok ? 0 : k + 1).filter(Boolean);
  let meld = 0, meldOk = true;
  if (!view.initial_done) {
    const startSets = view.startSets.map((s) => s.slice().sort((a, b) => a - b).join(","));
    const now = draft.table.map((s) => s.slice().sort((a, b) => a - b).join(","));
    for (const s of startSets) { const k = now.indexOf(s); if (k >= 0) now.splice(k, 1); else meldOk = false; }
    for (const s of draft.table) if (!s.some((i) => startIds.has(i))) meld += analyse(s).pts;
  }
  return { played, bad, meld, meldOk };
}

// ---- drawing the screen ----
function render(v) {
  if (!v) return;
  if (v.kind && v.kind !== PAGE_KIND) { location.href = "/" + v.kind + "?room=" + encodeURIComponent(room); return; }
  renderChat(v.chat);
  inLobby = v.stage === "lobby"; updateMusic();
  if (v.stage === "lobby") {
    show("lobby");
    $("roomcode").textContent = v.room;
    if (!$("sharemsg").textContent) $("sharemsg").textContent = shareLink();
    $("lobbyinfo").innerHTML = `👋 You joined as <b style="color:${nameColour(v.me)}">${esc(v.me)}</b>.<br>`
      + (v.is_host ? "Play alone, or invite friends (up to 4 players). Then press <b>Start game</b>."
                   : `Waiting for <b>${esc(v.host_name)}</b> to start the game…`);
    $("lobbylist").innerHTML = `<b>Players (${v.names.length}/${v.max})</b><br>` + v.names.map((n, k) =>
      `<span class="chip" style="background:${nameColour(n)}"></span>${k + 1}. ${esc(n)}`
      + (n === v.host_name ? `<span class="hostbadge">host</span>` : "")).join("<br>");
    $("hostbox").classList.toggle("hidden", !v.is_host);
    if (v.is_host) { fillSelect($("firstsel"), v.names); loadOptions(v.options); }
    $("rulesinfo").innerHTML = "<b>Game options:</b> " + describeOptions(v.options);
    $("rulesinfo").classList.toggle("hidden", !!v.is_host);
    $("startbtn").textContent = v.names.length === 1 ? "▶ Start solo game" : "▶ Start game";
    return;
  }
  show("game");
  if (v.version === version) return;
  version = v.version;
  view = v;
  remember(v.rack); for (const s of v.table) remember(s);
  if (v.final) for (const r of v.final.rows) remember(r.rack);
  if (v.my_turn) {
    if (draftTurn !== v.turn_no || !draft) {      // my turn just started (or was reset)
      draft = { table: v.table.map((s) => s.map((t) => t.id)), rack: v.rack.map((t) => t.id) };
      draftTurn = v.turn_no; selected.clear();
    }
    startIds = new Set(v.start_ids);
    view.startSets = v.start_sets || [];
  } else { draft = null; draftTurn = null; selected.clear(); }
  if (v.error) flash(v.error); else $("error").classList.add("hidden");
  draw();
  if (v.over && !wasOver) confetti();
  wasOver = !!v.over;
}

function draw() {
  const v = view; if (!v) return;
  const mine = !!myDraft();
  const tableSets = mine ? draft.table : v.table.map((s) => s.map((t) => t.id));
  const rackIds = mine ? draft.rack : v.rack.map((t) => t.id);

  // turn banner + players
  const yt = $("yourturn");
  if (v.over) yt.classList.add("hidden");
  else {
    yt.classList.remove("hidden");
    if (mine) { yt.className = "yourturn"; yt.style.color = ""; yt.style.borderColor = ""; yt.textContent = "🎲 Your turn"; }
    else { yt.className = "yourturn other"; yt.style.color = nameColour(v.active_name);
           yt.style.borderColor = nameColour(v.active_name); yt.textContent = v.active_name + "'s turn"; }
  }
  $("order").innerHTML = v.players.map((p) => {
    const you = p.name === v.me ? " (you)" : "";
    const extra = `<span class="cnt">· ${p.count} tile${p.count === 1 ? "" : "s"}${p.away ? " · away" : ""}</span>`;
    return p.active && !v.over
      ? `<span class="chipname now" style="background:${nameColour(p.name)}">▶ ${esc(p.name)}${you}${extra}</span>`
      : `<span class="chipname" style="color:${nameColour(p.name)}">${esc(p.name)}${you}${extra}</span>`;
  }).join("");
  $("poolinfo").textContent = v.pool + " tiles left to draw";
  if (v.over && v.is_host) loadOptions(v.options);

  // status + buttons
  let status = "";
  const chk = mine ? checkDraft() : null;
  if (v.over) {
    status = v.solo ? `🎉 <b>Game over</b> — ${esc(v.final.reason)}.`
                    : `🎉 <b>Game over</b> — ${esc(v.final.reason)}. <b>${esc(v.final.winner)} wins!</b> 🏆`;
  } else if (mine) {
    if (!v.initial_done) {
      status = `<b>First play:</b> new sets from your own tiles worth <b>${v.options.first}+ points</b> (now <b>${chk.meld}</b>).`;
    } else {
      status = `Rearrange freely — every set must be valid when you end your turn.`;
    }
    status += `<br><span class="small">Tap tiles, then <b>+</b> on a set or <b>New set</b> · played this turn: ${chk.played}</span>`;
  } else {
    const me = v.players.find((p) => p.name === v.me);
    status = `<b>${esc(v.active_name)}</b> is playing — watch the table change.`
           + (me && !me.out ? ` <span class="small">(Your first play needs ${v.options.first}+ points.)</span>` : "");
  }
  $("status").innerHTML = status;
  $("status").classList.toggle("over", !!v.over);
  $("btnrow").classList.toggle("hidden", !mine);
  if (mine) {
    const ready = chk.played > 0 && !chk.bad.length && (v.initial_done || (chk.meldOk && chk.meld >= v.options.first));
    $("endbtn").disabled = !ready;
    $("endbtn").title = ready ? "" : (chk.played === 0 ? "Play at least one tile first"
                                   : chk.bad.length ? "Set " + chk.bad.join(", ") + " is not valid yet" : "Your first play needs " + v.options.first + " points");
    $("hintbtn").classList.toggle("hidden", !v.options.hints);
    $("resetbtn").disabled = false;
    $("drawbtn").textContent = v.pool > 0 ? "🎴 Draw" : "⏭ Pass";
  }
  $("notes").innerHTML = (v.notes || []).map(esc).join("<br>");

  // table
  const table = $("table"); table.innerHTML = "";
  if (!tableSets.length) table.innerHTML = `<div class="empty">The table is empty.</div>`;
  tableSets.forEach((ids, k) => {
    const row = document.createElement("div");
    const a = analyse(ids);
    row.className = "set" + (mine ? (a.ok ? " ok" : " bad") : "") + (hintSet === ids ? " hintset" : "");
    for (const id of ids) {
      const el = tileEl(id);
      if (mine && !startIds.has(id)) el.classList.add("fresh");
      if (hintIds.has(id)) el.classList.add("hint");
      if (selected.has(id)) el.classList.add("sel");
      if (mine && !canMove(id)) el.classList.add("locked");
      el.addEventListener("click", () => tapTile(id));
      row.appendChild(el);
    }
    if (mine && selected.size && (v.initial_done || !ids.some((i) => startIds.has(i)))) {
      const slot = document.createElement("button"); slot.className = "slot"; slot.textContent = "+";
      slot.addEventListener("click", () => addToSet(k));
      row.appendChild(slot);
    }
    table.appendChild(row);
  });
  $("newset").classList.toggle("hidden", !(mine && selected.size));

  // rack
  const rack = $("rack"); rack.innerHTML = "";
  for (const id of sortRack(rackIds)) {
    const el = tileEl(id);
    if (selected.has(id)) el.classList.add("sel");
    if (hintIds.has(id)) el.classList.add("hint");
    el.addEventListener("click", () => tapTile(id));
    rack.appendChild(el);
  }
  if (!rackIds.length) rack.innerHTML = `<div class="empty">No tiles left!</div>`;
  $("rackhead").textContent = `Your tiles (${rackIds.length})`;
  const tableSel = [...selected].some((i) => !draft || !draft.rack.includes(i));
  $("torack").classList.toggle("hidden", !(mine && tableSel));
  $("rackcard").classList.toggle("hidden", !!v.over);
  $("tablecard").classList.toggle("hidden", false);

  // end of game
  const fin = $("final");
  if (v.final) {
    const medals = ["🥇", "🥈", "🥉"];
    fin.innerHTML = `<div class="finalhead">🏁 Final scores</div>` + v.final.rows.map((r, k) =>
      `<div class="card"><div class="me"><span><span class="rank">${medals[k] || (k + 1) + "."}</span>`
      + `<span style="color:${nameColour(r.name)}">${esc(r.name)}</span>${r.name === v.me ? " (you)" : ""}</span>`
      + `<span class="pts">${r.score > 0 ? "+" : ""}${r.score} pts</span></div>`
      + `<div class="tilerow frow">${r.rack.length ? r.rack.map((t) => tileEl(t.id, { small: true }).outerHTML).join("")
                                                   : "<span class='small'>No tiles left 🎉</span>"}</div></div>`).join("");
    fin.classList.remove("hidden");
  } else { fin.classList.add("hidden"); fin.innerHTML = ""; }
  $("againbox").classList.toggle("hidden", !(v.over && v.is_host));
  $("againwait").classList.toggle("hidden", !(v.over && !v.is_host));
  $("hostname").textContent = v.host_name || "";
  if (v.over && v.is_host) fillSelect($("againsel"), v.order.filter((n) => (v.present || []).includes(n)));
}

// ---- game options (host) ----
const OPTION_FIELDS = [
  ["jokers", "🃏 Jokers", [[2, "2 jokers (classic)"], [4, "4 jokers (easier)"]]],
  ["first", "🎯 First play", [[30, "30 points (classic)"], [20, "20 points"], [0, "No minimum"]]],
  ["start", "🧮 Starting tiles", [[14, "14 tiles (classic)"], [10, "10 tiles (quicker)"]]],
  ["wrap", "🔁 Runs", [[false, "1 to 13 (classic)"], [true, "Wrap around (12-13-1)"]]],
  ["hints", "💡 Hints", [[true, "Hint button on"], [false, "No hints"]]],
];
function buildOptions(box) {
  box.innerHTML = OPTION_FIELDS.map(([key, label, choices]) =>
    `<div><label>${label}</label><select data-opt="${key}">`
    + choices.map(([val, text]) => `<option value="${String(val)}">${text}</option>`).join("")
    + `</select></div>`).join("");
  box.querySelectorAll("select").forEach((sel) => sel.addEventListener("change", () => {
    for (const other of document.querySelectorAll(`select[data-opt="${sel.dataset.opt}"]`)) other.value = sel.value;
    optionsTouched = true;
  }));
}
let optionsTouched = false;
function loadOptions(o) {
  if (optionsTouched || !o) return;
  for (const sel of document.querySelectorAll("select[data-opt]")) sel.value = String(o[sel.dataset.opt]);
}
function readOptions() {
  const o = {};
  for (const sel of $("opts1").querySelectorAll("select")) {
    const v = sel.value;
    o[sel.dataset.opt] = v === "true" ? true : v === "false" ? false : parseInt(v, 10);
  }
  return o;
}
function describeOptions(o) {
  if (!o) return "";
  return [`${o.jokers} jokers`, o.first ? `first play ${o.first}+ points` : "no minimum first play",
          `${o.start} starting tiles`, o.wrap ? "runs wrap around (12-13-1)" : "runs 1–13",
          o.hints ? "hints on" : "no hints"].join(" · ");
}
buildOptions($("opts1")); buildOptions($("opts2"));

// ---- hints: a move you can make with your own tiles (no rearranging) ----
let hintIds = new Set(), hintSet = null;
function clearHint() { hintIds = new Set(); hintSet = null; }
function findHint() {
  const rack = draft.rack;
  let bestNew = null;
  for (let a = 0; a < rack.length; a++) for (let b = a + 1; b < rack.length; b++) for (let c = b + 1; c < rack.length; c++) {
    let ids = [rack[a], rack[b], rack[c]];
    if (!analyse(ids).ok) continue;
    for (const x of rack)                // grow it with real tiles (keep jokers for when they're needed)
      if (!ids.includes(x) && TILE[x].c !== JOKER && analyse(ids.concat([x])).ok) ids = ids.concat([x]);
    const pts = analyse(ids).pts;
    const jokers = ids.filter((i) => TILE[i].c === JOKER).length;
    const better = !bestNew || ids.length - jokers > bestNew.real
      || (ids.length - jokers === bestNew.real && (jokers < bestNew.jokers || (jokers === bestNew.jokers && pts > bestNew.pts)));
    if (better) bestNew = { ids, pts, jokers, real: ids.length - jokers };
  }
  let bestAdd = null;
  if (view.initial_done) {
    draft.table.forEach((set, k) => {
      let ids = [];
      for (const x of rack) if (TILE[x].c !== JOKER && analyse(set.concat(ids, [x])).ok) ids = ids.concat([x]);
      if (ids.length && (!bestAdd || ids.length > bestAdd.ids.length)) bestAdd = { set, k, ids };
    });
  }
  if (bestNew && (!bestAdd || bestNew.real >= bestAdd.ids.length)) return { kind: "new", ...bestNew };
  if (bestAdd) return { kind: "add", ...bestAdd };
  return null;
}
function showHint() {
  if (!myDraft()) return;
  clearHint();
  const h = findHint();
  if (!h) {
    flash("💡 No simple move with your own tiles. You might need to rearrange the table — or draw a tile.", true);
    draw(); return;
  }
  selected = new Set(h.ids); hintIds = new Set(h.ids);
  const names = h.ids.map((i) => { const t = TILE[i]; return t.c === JOKER ? "★" : TILE_COLOURS[t.c] + " " + t.n; }).join(", ");
  if (h.kind === "new") {
    flash(`💡 Make a new set: ${names} (${h.pts} points). They're selected — tap ➕ New set.`, true);
  } else {
    hintSet = h.set;
    flash(`💡 ${names} ${h.ids.length === 1 ? "fits" : "fit"} on the glowing set. They're selected — tap its + button.`, true);
  }
  draw();
}

// ---- buttons ----
$("hintbtn").addEventListener("click", showHint);
$("newset").addEventListener("click", newSet);
$("torack").addEventListener("click", backToRack);
$("sortnum").addEventListener("click", () => { rackMode = "num"; store("tiles_sort", rackMode); draw(); });
$("sortcol").addEventListener("click", () => { rackMode = "col"; store("tiles_sort", rackMode); draw(); });
$("endbtn").addEventListener("click", async () => {
  if (!myDraft()) return;
  clearTimeout(draftTimer);
  const r = await api("/api/act", { room, token, a: "end", table: draft.table, rack: draft.rack }).catch(() => null);
  if (r && !r.error) { version = -1; render(r); }
});
$("resetbtn").addEventListener("click", async () => {
  clearTimeout(draftTimer); draft = null; draftTurn = null; selected.clear();
  const r = await api("/api/act", { room, token, a: "reset" }).catch(() => null);
  if (r && !r.error) { version = -1; render(r); }
});
$("drawbtn").addEventListener("click", async () => {
  if (!myDraft()) return;
  const played = checkDraft().played;
  if (played && !confirm("Drawing a tile puts the tiles you played back on your rack. Continue?")) return;
  clearTimeout(draftTimer); draft = null; draftTurn = null; selected.clear();
  const r = await api("/api/act", { room, token, a: "draw" }).catch(() => null);
  if (r && !r.error) { version = -1; render(r); }
});
$("leavelobby").addEventListener("click", leave);
$("leavegame").addEventListener("click", leave);
$("joinbtn").addEventListener("click", join);
$("createbtn").addEventListener("click", create);
$("codejoin").addEventListener("click", () => {
  setRoom($("codein").value.toUpperCase().replace(/[^A-Z]/g, "").slice(0, 6));
  token = load("tiles_token_" + room); join();
});
$("codein").addEventListener("keydown", (e) => { if (e.key === "Enter") $("codejoin").click(); });
$("name").addEventListener("keydown", (e) => { if (e.key === "Enter") (room ? join : create)(); });
$("sharebtn").addEventListener("click", invite);
$("startbtn").addEventListener("click", () => startGame($("firstsel").value, readOptions()));
$("againbtn").addEventListener("click", () => { draft = null; draftTurn = null; startGame($("againsel").value, readOptions()); });
$("chatsend").addEventListener("click", sendChat);
$("chatin").addEventListener("keydown", (e) => { if (e.key === "Enter") sendChat(); });
$("chatpeek").addEventListener("click", () => { $("chatpeek").classList.add("hidden");
  $("chat").scrollIntoView({ behavior: "smooth" }); $("chatin").focus(); });
$("name").value = myName;
refreshHome();
if (room && token) poll(); else show("join");
setInterval(poll, 1000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) poll(); });
</script>
</body></html>
'''

# --------------------------------------------------------------------------- #
#  Rooms: each game has its own code (e.g. KQWX) and invite link /?room=KQWX
# --------------------------------------------------------------------------- #
CODE_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ"   # no I / O, to avoid confusion
MAX_PLAYERS = 4
PHONE_TIMEOUT = 25        # s without a poll during a game -> turns skipped
LOBBY_TIMEOUT = 120       # s without a poll in the lobby -> removed from the list
ROOM_TTL = 4 * 3600       # s without any activity -> room deleted
MAX_ROOMS = 500

LOCK = threading.Lock()
ROOMS = {}


class Room:
    def __init__(self, code, kind="tiles"):
        self.code = code
        self.kind = "tiles"
        self.max_players = MAX_PLAYERS
        self.options = dict(DEFAULT_OPTIONS)
        self.members = []      # {"name", "token", "pidx", "seen", "left"}
        self.host = None       # the member who can start / restart the game
        self.game = None
        self.version = 0
        self.recent = []
        self.chat = []
        self.chat_id = 0
        self.touched = time.time()

    # helpers ------------------------------------------------------------------
    def present(self):
        return [m for m in self.members if not m.get("left")]

    def lobby_names(self):
        return [m["name"] for m in self.present()]

    def unique_name(self, name):
        existing, base, k = self.lobby_names(), name, 2
        while name in existing:
            name, k = f"{base} {k}", k + 1
        return name

    def bump(self, notes=()):
        self.version += 1
        notes = list(notes)
        if any(n.startswith("Game started") for n in notes):
            self.recent = []
        self.recent = (self.recent + notes)[-3:]

    def pick_host(self):
        if self.host in self.present():
            return
        now = time.time()
        alive = [m for m in self.present() if now - m["seen"] < PHONE_TIMEOUT] or self.present()
        self.host = alive[0] if alive else None
        if self.host is not None:
            self.bump([f"{self.host['name']} is now the host."])

    def by_token(self, token):
        if not token:
            return None
        for m in self.members:
            if m.get("token") == token and not m.get("left"):
                return m
        return None

    def touch(self, m):
        now = time.time()
        m["seen"] = now
        self.touched = now
        g = self.game
        if g is not None and m["pidx"] is not None and m["pidx"] in g.away and not g.over:
            g.away.discard(m["pidx"])
            self.bump([f"{m['name']} is back."])

    def housekeeping(self):
        now = time.time()
        if self.game is None:
            for m in list(self.members):
                if now - m["seen"] > LOBBY_TIMEOUT or m.get("left"):
                    self.members.remove(m)
                    self.bump()
        else:
            g = self.game
            for m in self.present():
                if (m["pidx"] is not None and m["pidx"] not in g.away and not g.over
                        and now - m["seen"] > PHONE_TIMEOUT):
                    g.set_away(m["pidx"])
                    self.bump([f"{m['name']} lost connection. Their turns are skipped "
                               "until they come back."])
        self.pick_host()

    # chat ---------------------------------------------------------------------
    def add_chat(self, name, text):
        text = clean_chat(text)
        if not text:
            return
        self.chat_id += 1
        self.chat = (self.chat + [{"id": self.chat_id, "name": name, "text": text}])[-100:]
        self.version += 1

    # players ------------------------------------------------------------------
    def add_member(self, name):
        m = {"name": self.unique_name(name), "token": secrets.token_hex(12), "pidx": None,
             "seen": time.time(), "left": False}
        self.members.append(m)
        if self.host is None:
            self.host = m
        self.bump()
        return m

    def join(self, name, token):
        m = self.by_token(token)
        if m is not None:
            return m, None
        name = clean_name(name)
        if self.game is None:
            if len(self.present()) >= self.max_players:
                return None, f"This game is full ({self.max_players} players)."
            return self.add_member(name), None
        # game running: take back your seat by using the same name
        for m in self.members:
            if m["name"] == name and m["pidx"] is not None:
                m.update(token=secrets.token_hex(12), left=False, seen=time.time())
                self.game.away.discard(m["pidx"])
                self.bump([f"{name} joined again."])
                return m, None
        return None, ("This game has already started. To get your seat back, use exactly "
                      "the same name as before — or ask the host to play again after this game.")

    def leave(self, m):
        m["left"], m["token"] = True, None
        if self.game is None:
            self.members.remove(m)
            self.bump()
        else:
            if m["pidx"] is not None and m["pidx"] not in self.game.away:
                self.game.set_away(m["pidx"])
            self.bump([f"{m['name']} left the game. Their turns are skipped."])
        self.pick_host()

    def start(self, first, options=None):
        now = time.time()
        self.members = [m for m in self.present()
                        if m is self.host or now - m["seen"] < PHONE_TIMEOUT]
        names = [m["name"] for m in self.members]
        if first not in names:
            first = None
        if options is not None:
            self.options = clean_options(options)
        self.game = TilesGame(names, pick_first(names, first), self.options)
        for k, m in enumerate(self.members):
            m["pidx"] = k
        self.bump([f"Game started — good luck! {names[self.game.active]} starts."])

    # what one player is allowed to see -----------------------------------------
    def view(self, m):
        base = {"room": self.code, "kind": self.kind, "max": self.max_players, "options": self.options,
                "me": m["name"], "version": self.version,
                "is_host": m is self.host, "host_name": self.host["name"] if self.host else "",
                "chat": self.chat[-50:]}
        if self.game is None or m["pidx"] is None:
            base.update(stage="lobby", names=self.lobby_names())
            return base
        base.update(stage="game", notes=self.recent, present=self.lobby_names())
        base.update(self.game.view(m["pidx"]))
        return base


def new_code():
    for length in (4, 4, 4, 5, 5, 6):
        code = "".join(random.choice(CODE_CHARS) for _ in range(length))
        if code not in ROOMS:
            return code
    return None


def cleanup_rooms():
    now = time.time()
    for code in [c for c, r in ROOMS.items() if now - r.touched > ROOM_TTL]:
        del ROOMS[code]


GONE = {"error": "No game found with that code. Check the code, or create a new game. "
                 "(Games disappear after a few quiet hours.)", "gone": True}


def handle_api(path, query, data):
    """Runs inside LOCK. Returns a JSON-able dict."""
    cleanup_rooms()
    if path == "/api/create":
        if len(ROOMS) >= MAX_ROOMS:
            return {"error": "The server is busy, please try again later."}
        code = new_code()
        if code is None:
            return {"error": "Please try again."}
        room = ROOMS[code] = Room(code)
        m = room.add_member(clean_name(data.get("name")))
        return {"room": code, "kind": room.kind, "token": m["token"], "name": m["name"],
                "view": room.view(m)}

    code = str(data.get("room") or (query.get("room") or [""])[0]).upper()
    room = ROOMS.get(code)
    if room is None:
        return GONE
    token = data.get("token") or (query.get("token") or [""])[0]

    if path == "/api/join":
        m, err = room.join(data.get("name"), token)
        if err:
            return {"error": err}
        room.touch(m)
        room.housekeeping()
        return {"room": code, "token": m["token"], "name": m["name"], "view": room.view(m)}

    m = room.by_token(token)
    if m is None:
        return {"error": "unknown"}
    room.touch(m)
    room.housekeeping()

    if path == "/api/state":
        pass
    elif path == "/api/act" and room.game is not None and m["pidx"] is not None:
        if data.get("a") in ("draft", "reset", "draw", "end"):
            room.bump(room.game.apply(m["pidx"], data))
    elif path == "/api/start":
        if m is room.host and (room.game is None or room.game.over):
            first = data.get("first")
            room.start(first if isinstance(first, str) else None, data.get("options"))
    elif path == "/api/chat":
        room.add_chat(m["name"], data.get("text"))
    elif path == "/api/leave":
        room.leave(m)
        return {"ok": True}
    return room.view(m)


MANIFEST = json.dumps({"name": "Mathematical Tiles", "short_name": "Tiles", "start_url": "/",
                       "display": "fullscreen", "background_color": "#ffecd2",
                       "theme_color": "#6a1b9a"}).encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    server_version = "MathematicalTiles"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):      # keep the server log quiet (phones poll every second)
        pass

    def send(self, status, body, ctype):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def redirect(self, where):
        self.send_response(302)
        self.send_header("Location", where)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def route(self, data):
        url = urllib.parse.urlsplit(self.path)
        if url.path in ("/", "/index.html", "/tiles"):
            return self.send(200, PAGE_BYTES, "text/html; charset=utf-8")
        if url.path == "/manifest.json":
            return self.send(200, MANIFEST, "application/manifest+json")
        if url.path == "/healthz":
            return self.send(200, b"ok", "text/plain")
        if url.path.startswith("/api/"):
            with LOCK:
                try:
                    result = handle_api(url.path, urllib.parse.parse_qs(url.query), data)
                except Exception as exc:     # never take the whole server down
                    print("error:", repr(exc), flush=True)
                    result = {"error": "Something went wrong, please try again."}
            return self.send(200, json.dumps(result).encode("utf-8"), "application/json")
        return self.send(404, b"Not found", "text/plain")

    def do_GET(self):
        self.route({})

    def do_HEAD(self):
        self.route({})

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > 65536:
            return self.send(413, b"Too large", "text/plain")
        raw = self.rfile.read(length) if length else b""
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
            if not isinstance(data, dict):
                data = {}
        except ValueError:
            data = {}
        self.route(data)


PAGE_BYTES = TILES_PAGE.encode("utf-8")


def main():
    port = int(os.environ.get("PORT", "8000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.daemon_threads = True
    print(f"Mathematical Tiles server running on port {port}  —  open http://localhost:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
