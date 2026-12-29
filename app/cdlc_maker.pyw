"""RS2014 CDLC Maker: a small window for make_cdlc.

Start it from the desktop / Start menu shortcut (made by setup), or drop an audio file, a tab
or a song folder on the shortcut. Songs from the Bass Trainer extension appear in the list.
"""

from __future__ import annotations

import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from rs2014conv import config, maker  # noqa: E402
from rs2014conv.desktop import WWISE_DOWNLOAD, check_setup, find_rocksmith_dlc, find_wwise, stop_process  # noqa: E402

BG, PANEL, TEXT, MUTED, ACCENT, RED, GREEN = "#15171c", "#1d2027", "#e8e8ea", "#9aa0aa", "#f2c418", "#e8202a", "#5fd38d"
AUDIO_TYPES = [("Audio", " ".join(f"*{e}" for e in sorted(maker.AUDIO_EXT))), ("All files", "*.*")]
TAB_TYPES = [("Tabs", "*.gp3 *.gp4 *.gp5 *.gpx *.gp *.btchart.json *.txt"), ("All files", "*.*")]


START_ROCKSMITH = "steam://rungameid/221680"


def clock(seconds: float) -> str:
    return f"{int(seconds) // 60}:{int(seconds) % 60:02d}"


def short(path: str) -> str:
    """The end of a long path (…\\Rocksmith2014\\dlc)."""
    parts = Path(path).parts
    return path if len(path) <= 40 else os.sep.join(("…", *parts[-2:]))


def open_path(p: Path) -> None:
    if sys.platform == "win32":
        os.startfile(str(p))  # noqa: S606
    else:
        subprocess.Popen(["xdg-open", str(p)])


class App:
    def __init__(self, root: tk.Tk, start: Path | None = None):
        self.root = root
        self.song: maker.Song | None = None
        self.proc: subprocess.Popen | None = None
        self.lines: queue.Queue = queue.Queue()
        self.songs: list = []
        self.stopping = False
        self.step = ""            # the build step on screen (the elapsed time is added to it)
        self.last_error = ""
        self.last_look = 0.0      # when the songs folder was last checked for changes
        root.title("RS2014 CDLC Maker")
        root.geometry(f"1000x{min(760, root.winfo_screenheight() - 90)}")
        root.minsize(820, 560)
        root.configure(bg=BG)
        icon = ROOT / "app" / "icon.ico"
        if icon.exists() and sys.platform == "win32":
            root.iconbitmap(str(icon))
        self._style()
        self._layout()
        self.refresh_status()
        self.refresh_songs()
        if start:
            self.load(start)
        elif self.songs:
            self.select(0)
        threading.Thread(target=self._check_update, daemon=True).start()
        root.after(100, self._pump)
        root.protocol("WM_DELETE_WINDOW", self.close)
        # Coming back to the window (from Chrome, from installing Wwise...): show what changed.
        root.bind("<FocusIn>", lambda e: e.widget is root and self.look_again())

    # ------------------------------------------------------------------ layout
    def _style(self):
        s = ttk.Style()
        s.theme_use("clam")
        s.configure(".", background=BG, foreground=TEXT, fieldbackground=PANEL, bordercolor="#3a3f49",
                    lightcolor="#2a2e36", darkcolor="#2a2e36", troughcolor="#0e1014", font=("Segoe UI", 10))
        s.configure("TFrame", background=BG)
        s.configure("Panel.TFrame", background=PANEL)
        s.configure("TLabel", background=BG, foreground=TEXT)
        s.configure("Panel.TLabel", background=PANEL)
        s.configure("Muted.TLabel", background=PANEL, foreground=MUTED, font=("Segoe UI", 9))
        s.configure("Head.TLabel", background=BG, foreground=ACCENT, font=("Segoe UI", 15, "bold"))
        s.configure("Sub.TLabel", background=PANEL, foreground=ACCENT, font=("Segoe UI", 10, "bold"))
        s.configure("Ok.TLabel", background=PANEL, foreground=GREEN)
        s.configure("Warn.TLabel", background=PANEL, foreground="#ffb347")
        s.configure("TButton", background="#2a2e36", foreground=TEXT, padding=(10, 5), borderwidth=1)
        s.map("TButton", background=[("active", "#343944"), ("disabled", "#20232a")], foreground=[("disabled", "#5a606b")])
        s.configure("Accent.TButton", background="#3a3110", foreground=ACCENT)
        s.map("Accent.TButton", background=[("active", "#4a3f16"), ("disabled", "#20232a")])
        s.configure("Big.TButton", background=RED, lightcolor=RED, darkcolor=RED, bordercolor=RED, foreground="#ffffff", font=("Segoe UI", 11, "bold"), padding=(18, 8))
        s.map("Big.TButton", background=[("active", "#ff3a44"), ("disabled", "#5a2a2e")])
        s.configure("TEntry", fieldbackground="#0e1014", foreground=TEXT, insertcolor=TEXT, padding=(5, 3))
        s.map("TEntry", bordercolor=[("focus", ACCENT)], lightcolor=[("focus", ACCENT)], foreground=[("disabled", MUTED)],
              fieldbackground=[("disabled", "#15171c")])
        s.configure("TCombobox", fieldbackground="#0e1014", foreground=TEXT, background="#2a2e36", arrowcolor=TEXT)
        s.map("TCombobox", fieldbackground=[("readonly", "#0e1014")], foreground=[("disabled", "#5a606b")])
        # The combobox's drop-down list is a plain Tk listbox (white by default).
        for k, v in (("background", "#0e1014"), ("foreground", TEXT), ("selectBackground", "#3a3110"), ("selectForeground", ACCENT)):
            self.root.option_add(f"*TCombobox*Listbox.{k}", v)
        s.configure("Horizontal.TProgressbar", background=ACCENT, troughcolor="#0e1014")

    def _layout(self):
        top = ttk.Frame(self.root, padding=(14, 10))
        top.pack(fill="x")
        ttk.Label(top, text="RS2014 CDLC Maker", style="Head.TLabel").pack(side="left")
        self.update_btn = ttk.Button(top, text="Check for updates", command=self.run_update)
        self.update_btn.pack(side="right")
        self.version_lbl = ttk.Label(top, text="", foreground=MUTED)
        self.version_lbl.pack(side="right", padx=8)

        # The status bar first, so it always keeps its place at the bottom.
        bottom = ttk.Frame(self.root, style="Panel.TFrame", padding=(14, 8))
        bottom.pack(fill="x", side="bottom")
        ttk.Button(bottom, text="Check my setup", command=self.show_setup).pack(side="right", padx=(8, 0))
        self.wwise_btn = ttk.Button(bottom, text="How to install Wwise", command=self.wwise_help)
        self.wwise_lbl = ttk.Label(bottom, text="", style="Panel.TLabel")
        self.wwise_lbl.pack(side="right")
        ttk.Button(bottom, text="Change…", command=self.change_dlc).pack(side="left", padx=(0, 8))
        self.dlc_lbl = ttk.Label(bottom, text="", style="Panel.TLabel")
        self.dlc_lbl.pack(side="left")

        body = ttk.Frame(self.root, padding=(14, 0, 14, 8))
        body.pack(fill="both", expand=True)
        # Songs list
        left = ttk.Frame(body, style="Panel.TFrame", padding=10)
        left.pack(side="left", fill="y")
        ttk.Label(left, text="YOUR SONGS", style="Sub.TLabel").pack(anchor="w")
        self.listbox = tk.Listbox(left, width=34, bg="#0e1014", fg=TEXT, selectbackground="#3a3110", selectforeground=ACCENT,
                                  highlightthickness=0, borderwidth=0, activestyle="none", font=("Segoe UI", 10))
        self.listbox.pack(fill="y", expand=True, pady=6)
        self.listbox.bind("<<ListboxSelect>>", lambda e: self.listbox.curselection() and self.select(self.listbox.curselection()[0]))
        ttk.Label(left, text="✓ in Rocksmith   ○ made   • not made yet", style="Muted.TLabel").pack(anchor="w", pady=(0, 6))
        self.install_all_btn = ttk.Button(left, text="", style="Accent.TButton", command=self.install_all)
        self.new_btn = ttk.Button(left, text="+ New song (choose audio)…", command=self.new_song)
        self.new_btn.pack(fill="x")
        self.open_btn = ttk.Button(left, text="Open a song folder…", command=self.open_folder)
        self.open_btn.pack(fill="x", pady=(6, 0))
        ttk.Label(left, text="Songs from the Bass Trainer extension\nappear here too.", style="Muted.TLabel").pack(anchor="w", pady=(8, 0))
        self.tidy_btn = ttk.Button(left, text="Free up space", command=self.free_space)
        self.tidy_btn.pack(fill="x", pady=(8, 0))

        right = ttk.Frame(body, style="Panel.TFrame", padding=14)
        right.pack(side="left", fill="both", expand=True, padx=(10, 0))
        self.fields = {}
        form = ttk.Frame(right, style="Panel.TFrame")
        form.pack(fill="x")
        for r, (key, label) in enumerate([("title", "Title"), ("artist", "Artist"), ("album", "Album (optional)")]):
            ttk.Label(form, text=label, style="Panel.TLabel").grid(row=r, column=0, sticky="w", pady=3)
            e = ttk.Entry(form, width=48)
            e.grid(row=r, column=1, columnspan=2, sticky="we", pady=3, padx=(8, 0))
            self.fields[key] = e
        self.fields["album"].grid_configure(columnspan=1, padx=(8, 6))
        year = ttk.Frame(form, style="Panel.TFrame")
        year.grid(row=2, column=2, sticky="e")
        ttk.Label(year, text="Year", style="Panel.TLabel").pack(side="left", padx=(0, 6))
        self.fields["year"] = ttk.Entry(year, width=6)
        self.fields["year"].pack(side="left")
        for r, (key, label, cmd) in enumerate([("audio", "Audio", self.pick_audio), ("tab", "Bass tab (optional)", self.pick_tab),
                                               ("cover", "Cover (optional)", self.pick_cover)], start=3):
            ttk.Label(form, text=label, style="Panel.TLabel").grid(row=r, column=0, sticky="w", pady=3)
            e = ttk.Entry(form, width=48)
            e.grid(row=r, column=1, sticky="we", pady=3, padx=(8, 6))
            ttk.Button(form, text="Choose…", command=cmd).grid(row=r, column=2, sticky="e")
            self.fields[key] = e
        ttk.Label(form, text="empty = the album cover is looked up online (or a simple one is made)", style="Muted.TLabel").grid(row=6, column=1, columnspan=2, sticky="w", padx=(8, 0))
        ttk.Label(form, text="Tuning", style="Panel.TLabel").grid(row=7, column=0, sticky="w", pady=3)
        self.tuning = ttk.Combobox(form, width=20, values=["(automatic)", "E Standard", "Drop D", "Eb Standard", "D Standard",
                                                          "Drop C", "C Standard", "B E A D G"])
        self.tuning.grid(row=7, column=1, sticky="w", pady=3, padx=(8, 0))
        self.tuning.set("(automatic)")
        form.columnconfigure(1, weight=1)
        ttk.Label(right, text="Without a tab the bass is separated from the song and transcribed. With a tab "
                  "(Guitar Pro, or a Bass Trainer chart) the notes come from the tab.", style="Muted.TLabel",
                  wraplength=560).pack(anchor="w", pady=(4, 10))

        actions = ttk.Frame(right, style="Panel.TFrame")
        actions.pack(fill="x")
        self.make_btn = ttk.Button(actions, text="⚡ Make CDLC", style="Big.TButton", command=self.make)
        self.make_btn.pack(side="left")
        self.install_btn = ttk.Button(actions, text="Put into Rocksmith", style="Accent.TButton", command=self.install)
        self.play_btn = ttk.Button(actions, text="▶ Start Rocksmith", style="Accent.TButton", command=self.start_rocksmith)
        self.cancel_btn = ttk.Button(actions, text="Stop", command=self.cancel)
        results = ttk.Frame(right, style="Panel.TFrame")
        results.pack(fill="x", pady=(8, 0))
        self.out_btn = ttk.Button(results, text="Open output folder", command=lambda: self.result and open_path(self.result.out_dir))
        self.mix_btn = ttk.Button(results, text="▶ Listen to the check mix", command=lambda: self.result and self.result.check_mix and open_path(self.result.check_mix))
        self.repack_btn = ttk.Button(results, text="⟳ Build the .psarc again", command=self.repackage)
        self.results2 = ttk.Frame(right, style="Panel.TFrame")
        self.results2.pack(fill="x", pady=(6, 0))
        self.test_btn = ttk.Button(self.results2, text="▶ Test on the highway (Bass Trainer)", command=self.test_on_highway)
        self.report_btn = ttk.Button(self.results2, text="Report", command=lambda: self.result and open_path(self.result.out_dir / "report.txt"))
        self.progress = ttk.Progressbar(right, mode="determinate", maximum=100)
        self.step_lbl = ttk.Label(right, text="", style="Panel.TLabel", wraplength=600, justify="left")
        self.step_lbl.pack(anchor="w", pady=(10, 2))
        info = ttk.Frame(right, style="Panel.TFrame")
        info.pack(fill="x")
        self.cover_lbl = tk.Label(info, bg=PANEL, borderwidth=0)   # the cover in the CDLC (thumbnail)
        self.cover_lbl.pack(side="right", padx=(10, 0))
        self.cover_img = None
        self.checks_lbl = ttk.Label(info, text="", style="Warn.TLabel", wraplength=520, justify="left")
        self.checks_lbl.pack(anchor="w")
        self.log = tk.Text(right, height=8, bg="#0e1014", fg="#aeb5c4", insertbackground=TEXT, borderwidth=0, highlightthickness=0,
                           font=("Consolas", 9), wrap="word")
        self.log.pack(fill="both", expand=True, pady=(6, 0))
        self.result: maker.Result | None = None

    # ------------------------------------------------------------------ status
    def refresh_status(self):
        cfg = config.load(None)
        dest = (cfg.get("packaging") or {}).get("copy_to_folder") or ""
        if dest and not Path(dest).is_dir():
            found = find_rocksmith_dlc()   # e.g. Steam on another drive
            if found:
                config.save_user_setting("packaging", "copy_to_folder", str(found))
                dest = str(found)
        if dest and not Path(dest).is_dir():
            self.dlc_lbl.configure(text=f"⚠ Rocksmith's folder is gone: {short(dest)}", foreground="#ffb347")
        else:
            self.dlc_lbl.configure(text=f"CDLC go to {short(dest)}" if dest else "⚠ Rocksmith's dlc folder isn't set",
                                   foreground="")
        wwise = find_wwise(cfg)
        if wwise:
            # Remember it: builds started from Chrome may not see where Wwise is installed.
            if (cfg.get("packaging") or {}).get("wwise_console") != str(wwise):
                config.save_user_setting("packaging", "wwise_console", str(wwise))
            self.wwise_lbl.configure(text="Wwise ✓", style="Ok.TLabel")
            self.wwise_btn.pack_forget()
        else:
            self.wwise_lbl.configure(text="⚠ Wwise missing", style="Warn.TLabel")
            self.wwise_btn.pack(side="right", padx=6, before=self.wwise_lbl)
        v = maker.installed_version()
        self.version_lbl.configure(text=f"version {v[:7]}" if v else "")

    def _check_update(self):
        newest = maker.newest_version()
        mine = maker.installed_version()
        if newest and mine and newest[0] != mine:
            self.lines.put(("call", lambda: (self.update_btn.configure(text="⬆ Update available: install", style="Accent.TButton"),
                                             self.version_lbl.configure(text=f"new: {newest[1][:60]}"))))

    def run_update(self):
        script = ROOT / "install.ps1"
        if sys.platform != "win32" or not script.exists():
            messagebox.showinfo("Update", "Run install.ps1 -Update (Windows) to update.")
            return
        if maker.newest_version() and "available" not in self.update_btn.cget("text") and not messagebox.askyesno(
                "Update", "This is the newest version already.\n\nInstall it again (repairs a broken installation)?"):
            return
        if self.proc:
            messagebox.showinfo("Update", "Wait until the CDLC is finished.")
            return
        subprocess.Popen(["powershell", "-NoExit", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), "-Update"],
                         creationflags=subprocess.CREATE_NEW_CONSOLE)
        self.root.destroy()   # the updater starts the app again when it's done

    def test_on_highway(self):
        """Open the finished chart with its audio in the Bass Trainer player (Chrome)."""
        if not self.song or not self.song.folder:
            return
        from rs2014conv.desktop import open_in_bass_trainer

        if not open_in_bass_trainer(self.song.folder):
            messagebox.showinfo("Test on the highway",
                                "Couldn't start Chrome with the Bass Trainer player. Open the player yourself "
                                "(Bass Trainer → Library → Player), click Open… and choose these two files from "
                                "the output folder's 'project' folder:\n\n  arr_bass_RS2.xml\n  audio.ogg (or audio.flac)")
            if self.result:
                open_path(self.result.out_dir / "project")

    def free_space(self):
        """Shrink every song's output (MP3 check mixes, small project audio) and empty the cache."""
        if self.proc:
            messagebox.showinfo("Free up space", "Wait until the CDLC is finished.")
            return
        if not messagebox.askokcancel("Free up space",
                                      "This keeps every finished CDLC and what's needed to build it again, "
                                      "but compresses the check mixes and the songs' work audio, and empties "
                                      "the cache (building a song again then separates the bass again).\n\nContinue?"):
            return
        self.tidy_btn.configure(state="disabled", text="Freeing up space…")

        def work():
            from rs2014conv import tidy

            try:
                cfg = config.load(None)
                keep = bool((cfg.get("output") or {}).get("keep_everything"))
                msg = f"Done: {tidy.mb(tidy.tidy_all(maker.songs_dir(cfg), Path(cfg['cache_dir']), keep))} freed."
            except Exception as e:  # noqa: BLE001
                msg = f"Something went wrong: {e}"

            def done():
                self.tidy_btn.configure(state="normal", text="Free up space")
                self.refresh_songs()
                self.show_result(self.current_result())   # the buttons point at the new (compressed) files
                messagebox.showinfo("Free up space", msg)
            self.lines.put(("call", done))
        threading.Thread(target=work, daemon=True).start()

    def change_dlc(self):
        d = filedialog.askdirectory(title="Rocksmith 2014's dlc folder (Steam\\steamapps\\common\\Rocksmith2014\\dlc)")
        if d:
            config.save_user_setting("packaging", "copy_to_folder", d)
            self.refresh_status()
            self.refresh_songs()
            if not self.proc:
                self.show_result(self.current_result())

    def wwise_help(self):
        messagebox.showinfo("Install Wwise (once)",
                            "Rocksmith needs its audio in Wwise's format, and only Wwise can make it. It is free, "
                            "but needs an Audiokinetic account:\n\n"
                            "1. On the page that opens: create an account, download the Audiokinetic Launcher.\n"
                            "2. Launcher → Wwise tab → Install a new version → the newest 2023.1.x (not 2024/2025).\n"
                            "3. Tick only 'Authoring' under Packages, then Install.\n"
                            "4. Start Wwise once (Launcher → Wwise 2023 → Launch) and close it.\n\n"
                            "Then come back here: Wwise is found automatically.")
        webbrowser.open(WWISE_DOWNLOAD)
        self.root.after(5000, self.refresh_status)

    def show_setup(self):
        """What's needed for a CDLC to be made and to show up in the game."""
        win = tk.Toplevel(self.root, bg=PANEL, padx=18, pady=14)
        win.title("Check my setup")
        win.transient(self.root)
        ttk.Label(win, text="IS EVERYTHING READY?", style="Sub.TLabel").pack(anchor="w", pady=(0, 8))
        marks = {"ok": ("✓ ", GREEN), "warn": ("⚠ ", "#ffb347"), "info": ("ⓘ ", MUTED)}
        for kind, text in check_setup(config.load(None)):
            mark, color = marks[kind]
            ttk.Label(win, text=mark + text, style="Panel.TLabel", foreground=color, wraplength=620, justify="left").pack(anchor="w", pady=3)
        ttk.Button(win, text="Close", command=win.destroy).pack(anchor="e", pady=(12, 0))
        win.bind("<Escape>", lambda e: win.destroy())
        self.setup_win = win

    # ------------------------------------------------------------------ into Rocksmith
    def install(self):
        """Copy this finished CDLC into Rocksmith's dlc folder."""
        dlc = maker.dlc_folder()
        if not self.result or not self.result.psarc:
            return
        if not dlc:
            messagebox.showinfo("Put into Rocksmith", "Choose Rocksmith's dlc folder first (Change… at the bottom).")
            return
        try:
            maker.install(self.result, dlc)
        except OSError as e:
            messagebox.showwarning("Put into Rocksmith", f"That didn't work: {e}")
            return
        self.refresh_songs()
        self.show_result(self.result)

    def install_all(self):
        """Every finished CDLC that isn't in Rocksmith (after reinstalling the game, say)."""
        dlc = maker.dlc_folder()
        todo = [res for _, _, res in self.songs if res and res.psarc and res.psarc not in self.in_game]
        if not dlc or not todo:
            return
        failed = []
        for res in todo:
            try:
                maker.install(res, dlc)
            except OSError as e:
                failed.append(str(e))
        self.refresh_songs()
        self.show_result(self.current_result())
        if failed:
            messagebox.showwarning("Put into Rocksmith", f"{len(todo) - len(failed)} of {len(todo)} copied.\n\n" + "\n".join(failed[:5]))
        else:
            messagebox.showinfo("Put into Rocksmith", f"{len(todo)} CDLC copied to Rocksmith. If the game is running, restart it.")

    def start_rocksmith(self):
        if sys.platform == "win32":
            os.startfile(START_ROCKSMITH)  # noqa: S606 - Steam starts the game
        else:
            webbrowser.open(START_ROCKSMITH)

    # ------------------------------------------------------------------ songs
    def refresh_songs(self, keep: Path | None = None):
        """Read the songs folder again; the shown song (or `keep`) stays selected."""
        self.songs = maker.list_songs()
        dlc = maker.dlc_folder()
        index = maker.dlc_index(dlc)
        self.in_game = {res.psarc for _, _, res in self.songs if maker.in_rocksmith(res, dlc, index)}
        self.seen = self._signature()
        keep = keep or (self.song.folder if self.song else None)
        self.listbox.delete(0, "end")
        for i, (folder, s, res) in enumerate(self.songs):
            mark = "⚠" if s.error else "•" if not (res and res.psarc) else "✓" if res.psarc in self.in_game else "○"
            self.listbox.insert("end", f"{mark} {s.artist} – {s.title}" if s.artist else f"{mark} {s.title}")
            if folder == keep:
                self.listbox.selection_set(i)
        waiting = sum(1 for _, _, res in self.songs if res and res.psarc and res.psarc not in self.in_game)
        if dlc and waiting:
            self.install_all_btn.configure(text=f"Put {waiting} finished CDLC into Rocksmith")
            self.install_all_btn.pack(fill="x", pady=(0, 6), before=self.new_btn)
        else:
            self.install_all_btn.pack_forget()

    def _signature(self):
        """Changes when a song is added, edited or built (also from Chrome)."""
        base = maker.songs_dir()
        files = list(base.glob("*/song.yaml")) + list(base.glob("*/output/*/report.txt")) if base.exists() else []
        out = set()
        for p in files:
            try:
                out.add((str(p), p.stat().st_mtime))
            except OSError:
                pass
        return out

    def look_again(self):
        if self.proc or time.time() - self.last_look < 3:
            return
        self.last_look = time.time()
        self.refresh_status()
        if self._signature() == self.seen:
            return
        self.refresh_songs()
        if not self.song and self.songs:
            self.select(0)
        elif self.song and self.song.folder:
            self.show_result(self.current_result())   # (what is typed in the form stays)

    def current_result(self) -> maker.Result | None:
        return maker.latest_result(self.song.folder) if self.song and self.song.folder else None

    def select(self, i: int):
        if self.proc or i >= len(self.songs):
            return
        folder, song, res = self.songs[i]
        self.listbox.selection_clear(0, "end")
        self.listbox.selection_set(i)
        self.show(song, res)

    def show(self, song: maker.Song, res: maker.Result | None = None):
        self.song = song
        for k in ("title", "artist", "album"):
            self.fields[k].delete(0, "end")
            self.fields[k].insert(0, getattr(song, k))
        self.fields["year"].delete(0, "end")
        if song.year:
            self.fields["year"].insert(0, str(song.year))
        for k in ("audio", "tab", "cover"):
            self.fields[k].delete(0, "end")
            p = song.path(getattr(song, k))
            self.fields[k].insert(0, str(p) if p else "")
            self.fields[k].xview_moveto(1)   # the file name is the interesting end
        self.tuning.set(song.tuning or "(automatic)")
        self.show_result(res)
        self.log.delete("1.0", "end")
        if song.error:
            self.step_lbl.configure(text=song.error + "  Fill in the form and make it again to repair it.", style="Warn.TLabel")
        elif not res and song.extra.get("chart_offset") is not None:
            self.step_lbl.configure(text=f"Synced in the Bass Trainer player (the tab starts {float(song.extra['chart_offset']):+.3f} s into the audio).")

    def show_result(self, res: maker.Result | None):
        self.result = res
        self.show_cover(res)
        for b in (self.out_btn, self.mix_btn, self.report_btn, self.repack_btn, self.test_btn, self.install_btn, self.play_btn):
            b.pack_forget()
        if res and res.rs2dlc:
            self.test_btn.pack(side="left")
        if res:
            if res.rs2dlc:   # also for a finished song: e.g. to get the album cover without a full rebuild
                self.repack_btn.pack(side="left", padx=(0, 8))
            self.out_btn.pack(side="left")
            if res.check_mix:
                self.mix_btn.pack(side="left", padx=(8, 0))
            self.report_btn.pack(side="left", padx=(8 if res.rs2dlc else 0, 0))
            there = maker.in_rocksmith(res, maker.dlc_folder())
            if res.psarc and there:
                self.play_btn.pack(side="left", padx=(8, 0))
            elif res.psarc:
                self.install_btn.pack(side="left", padx=(8, 0))
            done = ("✓ CDLC made and in Rocksmith" if there else "✓ CDLC made (not in Rocksmith yet)") if res.psarc else ("Made everything except the .psarc. Fix what's listed below, then "
                                                    "press ⟳ Build the .psarc again (takes seconds).")
            if res.tab:
                done += "  ·  notes " + ("transcribed from the audio (no tab)" if res.tab.startswith("(none") else f"from the tab {Path(res.tab).name}")
            self.step_lbl.configure(text=done, style="Ok.TLabel" if res.psarc else "Warn.TLabel")
            text = ("Please check:\n• " + "\n• ".join(res.checks)) if res.checks else "Nothing special to check. Still listen to the check mix once."
            if res.cover_source:
                text += f"\n\nCover: {res.cover_source}"
            self.checks_lbl.configure(text=text)
        else:
            self.step_lbl.configure(text="", style="Panel.TLabel")
            self.checks_lbl.configure(text="")

    def load(self, path: Path):
        if self.proc:
            return
        path = Path(path)
        try:
            song = maker.load_song(path)
        except Exception as e:  # noqa: BLE001
            messagebox.showerror("Can't open", str(e))
            return
        res = maker.latest_result(path) if path.is_dir() else None
        self.listbox.selection_clear(0, "end")
        for i, (folder, _, _) in enumerate(self.songs):
            if folder == song.folder:
                self.listbox.selection_set(i)
        self.show(song, res)
        if not song.folder:
            self.step_lbl.configure(text="New song: check title and artist, choose a bass tab if you have one, then ⚡ Make CDLC.")

    def new_song(self):
        f = filedialog.askopenfilename(title="The song's audio file", filetypes=AUDIO_TYPES)
        if f:
            self.load(Path(f))
            self.fields["title"].focus_set()

    def open_folder(self):
        d = filedialog.askdirectory(title="A song folder (with song.yaml, or the audio and tab)")
        if d:
            self.load(Path(d))

    def pick_audio(self):
        f = filedialog.askopenfilename(title="The song's audio file", filetypes=AUDIO_TYPES)
        if f:
            self.fields["audio"].delete(0, "end")
            self.fields["audio"].insert(0, f)
            self.fields["audio"].xview_moveto(1)
            if not self.fields["title"].get():
                a, t = maker.guess_from_name(Path(f))
                self.fields["title"].insert(0, t)
                if a and not self.fields["artist"].get():
                    self.fields["artist"].insert(0, a)

    def pick_cover(self):
        f = filedialog.askopenfilename(title="Cover image (optional)", filetypes=[("Images", "*.png *.jpg *.jpeg *.bmp *.webp"), ("All files", "*.*")])
        if f:
            self.fields["cover"].delete(0, "end")
            self.fields["cover"].insert(0, f)

    def show_cover(self, res):
        self.cover_img = None
        if res and res.cover:
            try:
                import base64
                from io import BytesIO

                from PIL import Image

                buf = BytesIO()
                Image.open(res.cover).convert("RGB").resize((96, 96)).save(buf, "PNG")
                self.cover_img = tk.PhotoImage(data=base64.b64encode(buf.getvalue()))   # Tk shows PNG itself
            except Exception:  # noqa: BLE001 - the preview is optional
                self.cover_img = None
        self.cover_lbl.configure(image=self.cover_img or "")

    def pick_tab(self):
        f = filedialog.askopenfilename(title="Bass tab (optional)", filetypes=TAB_TYPES)
        if f:
            self.fields["tab"].delete(0, "end")
            self.fields["tab"].insert(0, f)
            self.fields["tab"].xview_moveto(1)

    # ------------------------------------------------------------------ build
    def form_song(self) -> maker.Song:
        s = self.song or maker.Song()
        s.title, s.artist, s.album = (self.fields[k].get().strip() for k in ("title", "artist", "album"))
        y = self.fields["year"].get().strip()
        s.year = int(y) if y.isdigit() else 0
        s.audio, s.tab = self.fields["audio"].get().strip(), self.fields["tab"].get().strip()
        s.cover = self.fields["cover"].get().strip()
        t = self.tuning.get().strip()
        s.tuning = "" if t.startswith("(") else t
        return s

    def make(self):
        if self.proc:
            return
        s = self.form_song()
        missing = s.missing()
        if missing:
            messagebox.showwarning("Almost", "Please give " + ", ".join(missing) + ".")
            return
        if not s.tab and not messagebox.askyesno(
                "No tab chosen",
                "No bass tab is chosen, so the notes will be worked out from the audio (transcribed). "
                "That is much less exact than a tab.\n\nFor a Songsterr song, use the Bass Trainer's RS2014 kit "
                "(exactly the tab you see in the browser), or choose a tab file under 'Bass tab'.\n\n"
                "Transcribe from the audio anyway?"):
            return
        if s.folder is None and (maker.new_folder(s) / "song.yaml").exists():
            if not messagebox.askokcancel("You have this song already",
                                          f"{s.artist} – {s.title} is already in your list.\n\nUse the files chosen here for it and "
                                          "make it again? (To keep both, give this one another title, e.g. \"… (Live)\".)"):
                return
            maker.adopt_existing(s, maker.new_folder(s))
        s.error = ""
        folder = maker.save_song(s)
        self.song = s
        self.refresh_songs(keep=folder)
        self.show(s)   # (with what an existing song added)
        self._run(maker.build_command(folder), folder, "Starting… (the first song takes a few minutes; later ones are faster)")

    def repackage(self):
        if self.proc or not self.result or not self.song or not self.song.folder:
            return
        self.refresh_status()
        self._run(maker.repackage_command(self.result.out_dir), self.song.folder, "Building the .psarc…")

    def _run(self, cmd: list[str], folder: Path, first: str):
        self.show_result(None)
        self.log.delete("1.0", "end")
        self.step_lbl.configure(text=first, style="Panel.TLabel")
        self.set_busy(True)
        self.step, self.last_error, self.stopping = first, "", False
        self.cancel_btn.pack(side="left", padx=(8, 0))
        self.progress.pack(fill="x", before=self.step_lbl)
        self.progress.configure(value=0)
        self.run_started = time.time()
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
        self.proc = subprocess.Popen(cmd, cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     stdin=subprocess.DEVNULL, env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        threading.Thread(target=self._read, args=(self.proc, folder), daemon=True).start()

    def set_busy(self, busy: bool):
        """While a CDLC is made, the form belongs to that song."""
        state = "disabled" if busy else "normal"
        for w in (self.make_btn, self.new_btn, self.open_btn, self.install_all_btn, self.tidy_btn, self.listbox, *self.fields.values(), self.tuning):
            w.configure(state=state)

    def _read(self, proc, folder):
        for raw in proc.stdout:
            self.lines.put(("line", raw.decode("utf-8", errors="replace").rstrip()))
        self.lines.put(("done", (proc.wait(), folder)))

    def _pump(self):
        try:
            while True:
                kind, val = self.lines.get_nowait()
                if kind == "line" and val:
                    self.log.insert("end", val + "\n")
                    self.log.see("end")
                    if val.startswith("== "):
                        n, of, text = maker.step_info(val[3:])
                        self.step = f"Step {n} of {of}: {text}" if n else text
                        if n:
                            self.progress.configure(value=100 * (n - 0.5) / of)
                    elif val.startswith("FAILED:"):
                        self.last_error = val[7:].strip()
                elif kind == "call":
                    val()
                elif kind == "done":
                    self.finished(*val)
        except queue.Empty:
            pass
        if self.proc:
            self.step_lbl.configure(text=f"{'Stopping…' if self.stopping else self.step}   {clock(time.time() - self.run_started)}",
                                    style="Panel.TLabel")
        self.root.after(100, self._pump)

    def finished(self, code: int, folder: Path):
        self.proc = None
        self.progress.pack_forget()
        self.cancel_btn.pack_forget()
        self.set_busy(False)
        res = maker.latest_result(folder)
        self.refresh_songs(keep=folder)
        # Only a report written by this run counts (a stopped run leaves the old one).
        fresh = not self.stopping and res and (res.out_dir / "report.txt").stat().st_mtime >= self.run_started - 1
        self.show_result(res)
        if not fresh:
            old = "  (Below: the CDLC you made before.)" if res and res.psarc else ""
            if self.stopping:
                self.step_lbl.configure(text="Stopped." + old, style="Warn.TLabel")
            else:
                self.step_lbl.configure(text="That didn't work. " + (self.last_error or "The reason is at the end of the log.") + old, style="Warn.TLabel")
        self.stopping = False
        if self.root.focus_displayof() is None:
            self.root.bell()   # done while you were doing something else

    def cancel(self):
        self.stopping = True
        stop_process(self.proc)

    def close(self):
        if self.proc:
            if not messagebox.askyesno("A CDLC is being made", "Stop making this CDLC and close?"):
                return
            stop_process(self.proc)
        self.root.destroy()


def main():
    start = Path(sys.argv[1]) if len(sys.argv) > 1 and Path(sys.argv[1]).exists() else None
    root = tk.Tk()
    # The app has no console: show errors in a message and keep them in app/last_error.txt.
    def report(*exc):
        import traceback

        text = "".join(traceback.format_exception(*exc))
        (ROOT / "app" / "last_error.txt").write_text(text, encoding="utf-8")
        messagebox.showerror("RS2014 CDLC Maker", f"Something went wrong:\n\n{exc[1]}\n\n(Details: app\\last_error.txt)")
    root.report_callback_exception = report
    try:
        App(root, start)
    except Exception:  # noqa: BLE001
        report(*sys.exc_info())
        return
    root.mainloop()


if __name__ == "__main__":
    main()
