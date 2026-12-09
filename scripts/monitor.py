#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# A terminal dashboard for a running llama-server, the llama.cpp counterpart of `strata monitor`
# (stdlib only): polls /health, /props, /slots and /metrics once per interval and shows the
# server's state, each slot (prefill progress, tokens generated, live tok/s, speculative), prompt
# and generation tok/s from the /metrics counters, the KV cache usage when exported, and the GPU
# from nvidia-smi, with a short history of generation tok/s and VRAM. q quits. --once prints one
# plain-text frame (two polls an interval apart, so the rates exist) and exits 0, server or not.
# Read-only: it asks the server nothing that changes it. Rates from /metrics need the server
# started with --metrics (`las serve CONFIG -- --metrics`); without it they come from /slots.
# Needs: python3. The URL is --url, else --config's SERVER_URL as config.env resolves it (bash),
# else SERVER_URL from the environment, else the default configuration's. See docs/agent.md#monitor.
import argparse
import collections
import json
import locale
import os
import pathlib
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
HISTORY = 60
METRICS_HINT = "start with `las serve CONFIG -- --metrics` for tok/s from /metrics"


def resolve_url(config):
    """SERVER_URL as config.env resolves it for `config` (or for the environment's CONFIG and the
    recorded default when it is empty); None with the reason on stderr when config.env refuses."""
    script = 'if [ -n "$2" ]; then CONFIG="$2"; fi; . "$1/config.env" >/dev/null && printf %s "$SERVER_URL"'
    r = subprocess.run(["bash", "-c", script, "-", str(ROOT), config or ""], capture_output=True, text=True)
    if r.returncode != 0 or not r.stdout:
        print(f"xx monitor: {r.stderr.strip() or 'config.env set no SERVER_URL'}", file=sys.stderr)
        return None
    return r.stdout


def fetch(base, path, timeout):
    """(status, body text); status None and the error as body when nothing answered."""
    try:
        with urllib.request.urlopen(base.rstrip("/") + path, timeout=timeout) as r:
            return r.status, r.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")
    except (OSError, ValueError) as e:
        return None, f"{type(e).__name__}: {getattr(e, 'reason', e)}"


def as_json(body):
    try:
        return json.loads(body)
    except ValueError:
        return None


def parse_metrics(text):
    """Prometheus text: {name: summed value}, labels dropped."""
    out = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        name = parts[0].split("{", 1)[0]
        try:
            out[name] = out.get(name, 0.0) + float(parts[1])
        except ValueError:
            pass
    return out


def gpus():
    """One dict per GPU, or a string saying why there is none."""
    if not shutil.which("nvidia-smi"):
        return "no nvidia-smi"
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.used,memory.total,utilization.gpu,power.draw,temperature.gpu",
                            "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"nvidia-smi failed: {type(e).__name__}"
    if r.returncode != 0:
        return f"nvidia-smi failed: {(r.stderr or r.stdout).strip()[:80]}"
    out = []
    for line in r.stdout.strip().splitlines():
        f = [x.strip() for x in line.split(",")]
        if len(f) < 5:
            continue

        def num(s):
            try:
                return float(s)
            except ValueError:
                return None
        out.append({"name": f[0], "used": num(f[1]), "total": num(f[2]), "util": num(f[3]), "power": num(f[4]),
                    "temp": num(f[5]) if len(f) > 5 else None})
    return out or "nvidia-smi listed no GPU"


def slot_progress(s):
    """(prompt tokens, processed, decoded) of a /slots entry, each None when the build lacks it."""
    nt = s.get("next_token")
    if isinstance(nt, list):
        nt = nt[0] if nt else {}
    nt = nt or {}
    decoded = s.get("n_decoded", nt.get("n_decoded"))
    return s.get("n_prompt_tokens"), s.get("n_prompt_tokens_processed"), decoded


class Monitor:
    def __init__(self, url, timeout):
        self.url, self.timeout = url, timeout
        self.prev = None  # (time, metrics dict, {slot id: (processed, decoded)})
        self.gen_hist = collections.deque(maxlen=HISTORY)
        self.vram_hist = collections.deque(maxlen=HISTORY)

    def poll(self):
        now = time.monotonic()
        snap = {"url": self.url, "clock": time.strftime("%H:%M:%S")}
        status, body = fetch(self.url, "/health", self.timeout)
        snap["health"] = (status, as_json(body) if status else body)
        if status is not None:
            st, b = fetch(self.url, "/props", self.timeout)
            snap["props"] = as_json(b) if st == 200 else None
            st, b = fetch(self.url, "/slots", self.timeout)
            snap["slots"] = (st, as_json(b) if st == 200 else b)
            st, b = fetch(self.url, "/metrics", self.timeout)
            snap["metrics"] = (st, parse_metrics(b) if st == 200 else b)
        snap["gpu"] = gpus()
        self.rates(now, snap)
        return snap

    def rates(self, now, snap):
        metrics = snap.get("metrics", (None, None))
        m = metrics[1] if metrics[0] == 200 else None
        slots = snap.get("slots", (None, None))
        slots = slots[1] if slots[0] == 200 and isinstance(slots[1], list) else []
        per = {}
        for s in slots:
            _, proc, dec = slot_progress(s)
            per[s.get("id")] = (proc, dec)
        snap["prompt_rate"] = snap["gen_rate"] = None
        snap["slot_rates"] = {}
        if self.prev:
            t0, m0, per0 = self.prev
            dt = now - t0
            if dt > 0 and m is not None and m0 is not None:
                for key, name in (("prompt_rate", "llamacpp:prompt_tokens_total"),
                                  ("gen_rate", "llamacpp:tokens_predicted_total")):
                    if name in m and name in m0 and m[name] >= m0[name]:
                        snap[key] = (m[name] - m0[name]) / dt
            for sid, (proc, dec) in per.items():
                p0, d0 = per0.get(sid, (None, None))
                pr = (proc - p0) / dt if dt > 0 and None not in (proc, p0) and proc >= p0 else None
                gr = (dec - d0) / dt if dt > 0 and None not in (dec, d0) and dec >= d0 else None
                snap["slot_rates"][sid] = (pr, gr)
        had_prev = self.prev is not None
        self.prev = (now, m, per)
        # The history: /metrics' rate, else the slots' (the counters only move when a request ends).
        live = sum(g for _, g in snap["slot_rates"].values() if g) or None
        snap["live_gen"] = live
        gen = live if live is not None else snap["gen_rate"]
        if had_prev:
            self.gen_hist.append(gen or 0.0)
        g = snap["gpu"]
        if isinstance(g, list) and g and g[0]["used"] is not None:
            self.vram_hist.append(g[0]["used"])
        snap["gen_hist"], snap["vram_hist"] = list(self.gen_hist), list(self.vram_hist)


def sparkline(values, width, ascii_only, top=None):
    if not values or width <= 0:
        return ""
    ticks = " .:-=+*#" if ascii_only else " ▁▂▃▄▅▆▇█"
    vals = values[-width:]
    top = top or max(vals) or 1.0
    return "".join(ticks[min(len(ticks) - 1, int(round(v / top * (len(ticks) - 1))))] if v > 0 else ticks[0]
                   for v in vals)


def bar(frac, width, ascii_only):
    width = max(width, 1)
    n = int(round(max(0.0, min(1.0, frac)) * width))
    full, empty = ("#", "-") if ascii_only else ("█", "░")
    return full * n + empty * (width - n)


def fmt(v, unit="", digits=1):
    return "-" if v is None else f"{v:.{digits}f}{unit}"


def render(snap, width, ascii_only, interactive=True):
    """The frame as (text, style) lines; style is one of '', 'title', 'ok', 'warn', 'bad', 'dim'."""
    width = max(width, 20)
    lines = []
    add = lambda text, style="": lines.append((text, style))  # noqa: E731
    add(f"llama-server monitor  {snap['url']}  {snap['clock']}" + ("  (q quits)" if interactive else ""), "title")
    status, health = snap["health"]
    if status is None:
        add(f"no server at {snap['url']} ({health}) - polling", "bad")
    else:
        if status == 200:
            add("status   ok", "ok")
        else:
            msg = health.get("error", {}).get("message") if isinstance(health, dict) else None
            add(f"status   HTTP {status}{': ' + msg if msg else ''}", "warn")
        p = snap.get("props") or {}
        dgs = p.get("default_generation_settings") or {}
        alias = p.get("model_alias") or os.path.basename(p.get("model_path") or "") or "-"
        n_ctx = dgs.get("n_ctx", p.get("n_ctx"))
        build = p.get("build_info")
        add(f"model    {alias}   n_ctx {n_ctx if n_ctx is not None else '-'}   slots {p.get('total_slots', '-')}"
            + (f"   build {build}" if build else ""))

        mst, m = snap["metrics"]
        if mst == 200:
            kv = m.get("llamacpp:kv_cache_usage_ratio")
            add(f"tok/s    prompt {fmt(snap['prompt_rate'])}   gen {fmt(snap['gen_rate'])}   (from /metrics)"
                + (f"   kv {kv * 100:.0f}%" if kv is not None else "")
                + (f"   requests {m['llamacpp:requests_processing']:.0f} running" if "llamacpp:requests_processing" in m else ""))
        elif mst == 501:
            add(METRICS_HINT, "dim")
        else:
            add(f"/metrics HTTP {mst}", "dim")

        sst, slots = snap["slots"]
        if sst == 200 and isinstance(slots, list):
            for s in slots:
                sid = s.get("id", "?")
                busy = bool(s.get("is_processing"))
                total, proc, dec = slot_progress(s)
                pr, gr = snap["slot_rates"].get(s.get("id"), (None, None))
                head = (f"slot {sid:<3} {'busy' if busy else 'idle'}  ctx {s.get('n_ctx', '-')}"
                        + ("  spec" if s.get("speculative") else ""))
                add(head, "ok" if busy else "dim")
                if total:
                    frac = (proc or 0) / total
                    w = max(10, min(40, width - 44))
                    add(f"  prefill [{bar(frac, w, ascii_only)}] {proc or 0}/{total} {frac * 100:.0f}%"
                        + (f"  {pr:.0f} tok/s" if pr else ""))
                if dec is not None:
                    add(f"  decoded {dec}" + (f"  {gr:.1f} tok/s" if gr else ""))
        elif sst == 501:
            add("/slots disabled (--no-slots)", "dim")
        else:
            add(f"/slots HTTP {sst}", "dim")

    g = snap["gpu"]
    if isinstance(g, str):
        add(f"gpu      {g}", "dim")
    else:
        for i, d in enumerate(g):
            mem = (f"{d['used']:.0f}/{d['total']:.0f} MiB" if None not in (d["used"], d["total"]) else "- MiB")
            add(f"gpu {i}    {d['name']}  {mem}  util {fmt(d['util'], '%', 0)}  power {fmt(d['power'], ' W', 0)}  temp {fmt(d['temp'], 'C', 0)}")

    w = max(10, width - 16)
    if any(snap["gen_hist"]):
        add(f"gen tok/s {sparkline(snap['gen_hist'], w, ascii_only)}  {max(snap['gen_hist'][-w:]):.0f} max", "dim")
    if snap["vram_hist"] and isinstance(g, list) and g and g[0]["total"]:
        add(f"vram      {sparkline(snap['vram_hist'], w, ascii_only, g[0]['total'])}  of {g[0]['total']:.0f}", "dim")
    return [(t[:width], s) for t, s in lines]


def run_curses(mon, interval):
    import curses

    def loop(scr):
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        scr.timeout(100)
        styles = {"": curses.A_NORMAL, "title": curses.A_BOLD, "dim": curses.A_DIM,
                  "ok": curses.A_NORMAL, "warn": curses.A_BOLD, "bad": curses.A_BOLD}
        try:
            if curses.has_colors():
                curses.start_color()
                curses.use_default_colors()
                for i, (k, c) in enumerate((("ok", curses.COLOR_GREEN), ("warn", curses.COLOR_YELLOW),
                                            ("bad", curses.COLOR_RED)), 1):
                    curses.init_pair(i, c, -1)
                    styles[k] = curses.color_pair(i) | (curses.A_BOLD if k != "ok" else 0)
        except curses.error:
            pass
        ascii_only = "utf" not in (locale.getpreferredencoding(False) or "").lower()
        next_poll = 0.0
        snap = None
        while True:
            if time.monotonic() >= next_poll:
                snap = mon.poll()
                next_poll = time.monotonic() + interval
                h, w = scr.getmaxyx()
                scr.erase()
                for y, (text, style) in enumerate(render(snap, w - 1, ascii_only)[:h]):
                    try:
                        scr.addnstr(y, 0, text, max(w - 1, 0), styles.get(style, 0))
                    except curses.error:
                        pass
                try:
                    scr.refresh()
                except curses.error:
                    pass
            try:
                ch = scr.getch()
            except curses.error:
                ch = -1
            if ch in (ord("q"), ord("Q")):
                return
            if ch == curses.KEY_RESIZE:
                next_poll = 0.0

    locale.setlocale(locale.LC_ALL, "")
    try:
        curses.wrapper(loop)
    except KeyboardInterrupt:
        pass


def main():
    ap = argparse.ArgumentParser(description="Terminal dashboard for a running llama-server.")
    ap.add_argument("--url", help="the server, e.g. http://127.0.0.1:8080")
    ap.add_argument("--config", help="a configuration in configs/: its SERVER_URL")
    ap.add_argument("--interval", type=float, default=1.0, help="seconds between polls (default 1)")
    ap.add_argument("--timeout", type=float, default=2.0, help="seconds per request (default 2)")
    ap.add_argument("--once", action="store_true", help="print one plain-text frame and exit")
    a = ap.parse_args()
    url = a.url
    if not url and (a.config or not os.environ.get("SERVER_URL")):
        url = resolve_url(a.config)
        if url is None:
            return 1
    url = url or os.environ["SERVER_URL"]
    interval = max(a.interval, 0.05)
    mon = Monitor(url, a.timeout)
    if a.once or not sys.stdout.isatty():
        mon.poll()
        time.sleep(interval)
        width = shutil.get_terminal_size((100, 24)).columns
        ascii_only = "utf" not in (sys.stdout.encoding or "").lower()
        for text, _ in render(mon.poll(), width, ascii_only, interactive=False):
            print(text)
        return 0
    run_curses(mon, interval)
    return 0


if __name__ == "__main__":
    sys.exit(main())
