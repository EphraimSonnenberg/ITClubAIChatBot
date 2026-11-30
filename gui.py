"""Steve control panel - tkinter (Python builtin), no extra dependencies.

Start it with:  python gui.py

- Start/Stop Steve (runs run.py as a subprocess, live log below)
- If Steve is already running elsewhere, the panel just attaches to it
- Mode / voice indicators
- Mode buttons - dynamic, one per mode defined in config.json (add more
  from Discord with /addprompt, or from the admin UI)
- "Say" - push a line straight to the widget display/TTS
- Chat tab - talk to Steve directly from the panel

The control API needs Steve's admin token (widget.adminToken in
config.json). On the same machine it's read from config.json
automatically; for a remote Steve pass it once:

    python gui.py 192.168.1.50 --token <admin token>

or set STEVE_ADMIN_TOKEN, or just enter it when the panel asks - it's then
remembered in gui_token.txt next to this file.
"""

import argparse
import json
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
import urllib.error
import urllib.request
from pathlib import Path
from tkinter import scrolledtext, simpledialog, ttk

BASE = Path(__file__).parent
TOKEN_FILE = BASE / "gui_token.txt"

# point the panel at a remote Steve (e.g. on a VM):  python gui.py 192.168.1.50
_args = argparse.ArgumentParser(description="Steve control panel")
_args.add_argument("host", nargs="?", default="127.0.0.1", help="machine Steve runs on")
_args.add_argument("--token", default="", help="Steve's admin token (widget.adminToken)")
ARGS = _args.parse_args()
API = f"http://{ARGS.host}:8789"


def _initial_token():
    """--token, then $STEVE_ADMIN_TOKEN, then a remembered gui_token.txt,
    then this folder's config.json (when the panel runs next to Steve)."""
    if ARGS.token.strip():
        return ARGS.token.strip()
    if os.environ.get("STEVE_ADMIN_TOKEN", "").strip():
        return os.environ["STEVE_ADMIN_TOKEN"].strip()
    try:
        tok = TOKEN_FILE.read_text(encoding="utf-8").strip()
        if tok:
            return tok
    except OSError:
        pass
    try:
        cfg = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
        return str(cfg.get("widget", {}).get("adminToken", "") or "").strip()
    except Exception:
        return ""


TOKEN = _initial_token()


def _headers():
    h = {}
    if TOKEN:
        h["X-Admin-Token"] = TOKEN
    return h

BG = "#12121a"
FG = "#f2f2f7"
ACCENT = "#7c5cff"
DIM = "#8888a0"


class NeedToken(Exception):
    """Steve answered 401: the admin token is missing or wrong."""


def _send(req, timeout):
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise NeedToken() from e
        raise


def api_get(path, timeout=3):
    return _send(urllib.request.Request(API + path, headers=_headers()), timeout)


def api_post(path, payload, timeout=200):
    req = urllib.request.Request(API + path, data=json.dumps(payload).encode(),
                                 method="POST", headers=_headers())
    req.add_header("Content-Type", "application/json")
    return _send(req, timeout)


class SteveGUI:
    def __init__(self, root):
        self.root = root
        self.proc = None
        self.log_q = queue.Queue()
        self._asking_token = False
        root.title("Steve — Control Panel")
        root.geometry("780x560")
        root.configure(bg=BG)
        root.protocol("WM_DELETE_WINDOW", self.on_close)

        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure(".", background=BG, foreground=FG, fieldbackground="#1c1c28")
        style.configure("TNotebook.Tab", background="#1c1c28", foreground=FG, padding=(12, 5))
        style.map("TNotebook.Tab", background=[("selected", ACCENT)])
        style.configure("TButton", background="#2a2a3a", foreground=FG, padding=6)
        style.map("TButton", background=[("active", ACCENT)])

        # ---- top bar: process + status ----
        top = tk.Frame(root, bg=BG)
        top.pack(fill="x", padx=10, pady=(10, 4))
        self.start_btn = ttk.Button(top, text="▶ Start Steve", command=self.start_bot)
        self.start_btn.pack(side="left")
        self.stop_btn = ttk.Button(top, text="■ Stop", command=self.stop_bot)
        self.stop_btn.pack(side="left", padx=(6, 12))
        self.status_lbl = tk.Label(top, text="checking...", bg=BG, fg=DIM,
                                   font=("Segoe UI", 10))
        self.status_lbl.pack(side="left")

        # ---- personality row ----
        row = tk.Frame(root, bg=BG)
        row.pack(fill="x", padx=10, pady=4)
        tk.Label(row, text="Mode:", bg=BG, fg=FG).pack(side="left")
        self.mode_row = tk.Frame(row, bg=BG)
        self.mode_row.pack(side="left")
        self.mode_names = None   # None = not fetched yet; triggers first render
        tk.Label(row, text="   Say on stream:", bg=BG, fg=FG).pack(side="left")
        self.say_entry = tk.Entry(row, bg="#1c1c28", fg=FG, insertbackground=FG, width=30)
        self.say_entry.pack(side="left", fill="x", expand=True, padx=4)
        self.say_entry.bind("<Return>", lambda e: self.do_say())
        ttk.Button(row, text="Say", command=self.do_say).pack(side="left")

        # ---- tabs ----
        nb = ttk.Notebook(root)
        nb.pack(fill="both", expand=True, padx=10, pady=(4, 10))

        log_tab = tk.Frame(nb, bg=BG)
        nb.add(log_tab, text="  Log  ")
        self.log = scrolledtext.ScrolledText(log_tab, bg="#0c0c12", fg="#c8c8dc",
                                             insertbackground=FG, wrap="word",
                                             font=("Consolas", 9), state="disabled")
        self.log.pack(fill="both", expand=True)

        chat_tab = tk.Frame(nb, bg=BG)
        nb.add(chat_tab, text="  Chat with Steve  ")
        self.chat = scrolledtext.ScrolledText(chat_tab, bg="#0c0c12", fg=FG,
                                              insertbackground=FG, wrap="word",
                                              font=("Segoe UI", 10), state="disabled")
        self.chat.pack(fill="both", expand=True)
        self.chat.tag_config("me", foreground="#8ec5ff")
        self.chat.tag_config("steve", foreground="#b9a8ff")
        self.chat.tag_config("dim", foreground=DIM)
        chat_row = tk.Frame(chat_tab, bg=BG)
        chat_row.pack(fill="x", pady=(4, 0))
        self.chat_entry = tk.Entry(chat_row, bg="#1c1c28", fg=FG, insertbackground=FG)
        self.chat_entry.pack(side="left", fill="x", expand=True, padx=(0, 4))
        self.chat_entry.bind("<Return>", lambda e: self.do_chat())
        ttk.Button(chat_row, text="Send", command=self.do_chat).pack(side="left")

        self.root.after(200, self.drain_log)
        self.root.after(500, self.poll_status)
        self.root.after(500, self.poll_modes)

    # ---- bot process ----
    def start_bot(self):
        if self.proc and self.proc.poll() is None:
            return
        try:
            if api_get("/status", timeout=1):
                self.log_line("[gui] Steve is already running outside this panel — attached.\n")
                return
        except Exception:
            pass
        self.log_line("[gui] starting Steve...\n")
        self.proc = subprocess.Popen(
            [sys.executable, "-u", "run.py"], cwd=BASE,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        threading.Thread(target=self._pump_output, daemon=True).start()

    def stop_bot(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            self.log_line("[gui] Steve stopped.\n")
        self.proc = None

    def _pump_output(self):
        proc = self.proc
        for line in proc.stdout:
            self.log_q.put(line)
        self.log_q.put("[gui] Steve process exited.\n")

    def log_line(self, line):
        self.log_q.put(line)

    def drain_log(self):
        try:
            lines = []
            while True:
                lines.append(self.log_q.get_nowait())
        except queue.Empty:
            pass
        if lines:
            self.log.configure(state="normal")
            self.log.insert("end", "".join(lines))
            self.log.see("end")
            # keep the log from growing forever
            if float(self.log.index("end-1c").split(".")[0]) > 3000:
                self.log.delete("1.0", "1000.0")
            self.log.configure(state="disabled")
        self.root.after(200, self.drain_log)

    # ---- status polling ----
    def poll_status(self):
        def work():
            try:
                s = api_get("/status")
                voice = f" | voice: {s['voice']}" if s.get("voice") else ""
                text = f"Mode: {s['mode']} | AI: {s['provider']} ({s['model']}){voice}"
                color = "#40c463"
            except Exception:
                running = self.proc and self.proc.poll() is None
                text = "starting..." if running else "Steve is not running — hit Start"
                color = DIM
            self.root.after(0, lambda: self.status_lbl.config(text=text, fg=color))
        threading.Thread(target=work, daemon=True).start()
        self.root.after(3000, self.poll_status)

    # ---- admin token ----
    def need_token(self):
        """Called from worker threads on a 401: ask for the token once, on
        the Tk thread."""
        self.root.after(0, self._ask_token)

    def _ask_token(self):
        global TOKEN
        if self._asking_token:
            return
        self._asking_token = True
        try:
            tok = simpledialog.askstring(
                "Steve admin token",
                "Steve needs its admin token (widget.adminToken in its config.json,\n"
                "also printed in its log on first start):", show="*", parent=self.root)
        finally:
            self._asking_token = False
        if tok and tok.strip():
            TOKEN = tok.strip()
            try:
                TOKEN_FILE.write_text(TOKEN, encoding="utf-8")
                os.chmod(TOKEN_FILE, 0o600)
            except OSError as e:
                self.log_line(f"[gui] couldn't remember the token ({e})\n")
            self.log_line("[gui] admin token set\n")
            self.poll_modes(reschedule=False)

    # ---- mode buttons (dynamic - reflect whatever's in config.json) ----
    def poll_modes(self, reschedule=True):
        def work():
            try:
                cfg = api_get("/admin/config", timeout=3)
                names = sorted(k for k in (cfg.get("profiles") or {}) if k != "mode")
            except NeedToken:
                names = None
                self.need_token()
            except Exception:
                names = None   # leave whatever's currently shown alone on failure
            if names is not None and names != self.mode_names:
                self.root.after(0, lambda: self.rebuild_mode_buttons(names))
        threading.Thread(target=work, daemon=True).start()
        if reschedule:
            self.root.after(10000, self.poll_modes)

    def rebuild_mode_buttons(self, names):
        for w in self.mode_row.winfo_children():
            w.destroy()
        self.mode_names = names
        for mode in names:
            ttk.Button(self.mode_row, text=mode, width=8,
                       command=lambda m=mode: self.set_mode(m)).pack(side="left", padx=3)

    # ---- controls ----
    def set_mode(self, mode):
        def work():
            try:
                api_post("/control", {"mode": mode}, timeout=5)
                self.log_line(f"[gui] personality mode -> {mode}\n")
            except NeedToken:
                self.log_line("[gui] admin token missing or wrong\n")
                self.need_token()
            except Exception as e:
                self.log_line(f"[gui] failed ({e}) — is Steve running?\n")
        threading.Thread(target=work, daemon=True).start()

    def do_say(self):
        text = self.say_entry.get().strip()
        if not text:
            return
        self.say_entry.delete(0, "end")
        def work():
            try:
                api_post("/say", {"text": text}, timeout=5)
                self.log_line(f"[gui] on stream: {text}\n")
            except NeedToken:
                self.log_line("[gui] admin token missing or wrong\n")
                self.need_token()
            except Exception as e:
                self.log_line(f"[gui] say failed ({e}) — is Steve running?\n")
        threading.Thread(target=work, daemon=True).start()

    def do_chat(self):
        text = self.chat_entry.get().strip()
        if not text:
            return
        self.chat_entry.delete(0, "end")
        self.chat_append("You: ", "me", text + "\n")
        def work():
            try:
                reply = api_post("/chat", {"text": text}).get("reply")
                if reply:
                    self.root.after(0, lambda: self.chat_append("Steve: ", "steve", reply + "\n\n"))
                else:
                    self.root.after(0, lambda: self.chat_append(
                        "", "dim", "(no reply — AI backend unreachable?)\n\n"))
            except NeedToken:
                self.root.after(0, lambda: self.chat_append(
                    "", "dim", "(admin token missing or wrong)\n\n"))
                self.need_token()
            except Exception as e:
                self.root.after(0, lambda: self.chat_append(
                    "", "dim", f"(chat failed: {e} — is Steve running?)\n\n"))
        threading.Thread(target=work, daemon=True).start()

    def chat_append(self, prefix, tag, text):
        self.chat.configure(state="normal")
        if prefix:
            self.chat.insert("end", prefix, tag)
        self.chat.insert("end", text)
        self.chat.see("end")
        self.chat.configure(state="disabled")

    def on_close(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    SteveGUI(root)
    root.mainloop()
