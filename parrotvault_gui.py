#!/usr/bin/env python3
"""ParrotVault GUI (tkinter) - list installed tools, back them up, restore them."""
import contextlib
import io
import os
import queue
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import parrotvault as pv  # noqa: E402

CHECK, UNCHECK = "\u2611", "\u2610"


class QWriter(io.TextIOBase):
    """File-like object that forwards printed text to the GUI thread."""

    def __init__(self, q):
        self.q = q

    def write(self, s):
        self.q.put(s)
        return len(s)

    def flush(self):
        pass


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"ParrotVault {pv.VERSION}")
        self.geometry("1000x700")
        self.minsize(800, 560)
        self.q = queue.Queue()
        self.items = []
        self.checked = set()
        self.busy_flag = False

        self.src_var = tk.StringVar(value="all")
        self.search_var = tk.StringVar()
        self.showall = tk.BooleanVar(value=False)
        self.full = tk.BooleanVar(value=True)
        self.ess = tk.BooleanVar(value=False)
        self.status = tk.StringVar(value="")
        self.restore_file = tk.StringVar()
        self.restore_src = {s: tk.BooleanVar(value=True) for s in pv.SOURCES}

        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=8, pady=(8, 4))
        self.backup_tab = ttk.Frame(nb)
        self.restore_tab = ttk.Frame(nb)
        nb.add(self.backup_tab, text="  Backup  ")
        nb.add(self.restore_tab, text="  Restore  ")
        self.build_backup_tab()
        self.build_restore_tab()

        logf = ttk.LabelFrame(self, text="Log")
        logf.pack(fill="x", padx=8, pady=(0, 4))
        self.logbox = tk.Text(logf, height=9, state="disabled", wrap="word")
        sb = ttk.Scrollbar(logf, command=self.logbox.yview)
        self.logbox.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.logbox.pack(fill="x", expand=True)
        ttk.Label(self, textvariable=self.status, anchor="w").pack(fill="x", padx=10, pady=(0, 6))

        self.after(100, self.poll)
        self.load()

    # ------------------------------------------------------------ backup tab
    def build_backup_tab(self):
        top = ttk.Frame(self.backup_tab)
        top.pack(fill="x", padx=6, pady=6)
        ttk.Label(top, text="Source:").pack(side="left")
        cb = ttk.Combobox(top, textvariable=self.src_var, values=["all"] + pv.SOURCES, width=9, state="readonly")
        cb.pack(side="left", padx=(4, 10))
        cb.bind("<<ComboboxSelected>>", lambda e: self.refill())
        ttk.Label(top, text="Search:").pack(side="left")
        ent = ttk.Entry(top, textvariable=self.search_var, width=26)
        ent.pack(side="left", padx=(4, 10))
        self.search_var.trace_add("write", lambda *a: self.refill())
        ttk.Checkbutton(top, text="Include apt dependencies", variable=self.showall,
                        command=self.load).pack(side="left", padx=4)
        ttk.Button(top, text="Reload", command=self.load).pack(side="right")

        mid = ttk.Frame(self.backup_tab)
        mid.pack(fill="both", expand=True, padx=6)
        cols = ("sel", "source", "name", "version", "desc")
        self.tree = ttk.Treeview(mid, columns=cols, show="headings", selectmode="browse")
        for c, w, t in (("sel", 40, ""), ("source", 70, "Source"), ("name", 240, "Name"),
                        ("version", 150, "Version"), ("desc", 420, "Description")):
            self.tree.heading(c, text=t)
            self.tree.column(c, width=w, anchor="center" if c == "sel" else "w", stretch=(c == "desc"))
        vs = ttk.Scrollbar(mid, command=self.tree.yview)
        self.tree.configure(yscrollcommand=vs.set)
        vs.pack(side="right", fill="y")
        self.tree.pack(fill="both", expand=True)
        self.tree.bind("<Button-1>", self.on_click)
        self.tree.bind("<space>", self.on_space)

        btns = ttk.Frame(self.backup_tab)
        btns.pack(fill="x", padx=6, pady=6)
        ttk.Button(btns, text="Select all (shown)", command=lambda: self.mass("all")).pack(side="left")
        ttk.Button(btns, text="Select none", command=lambda: self.mass("none")).pack(side="left", padx=4)
        ttk.Button(btns, text="Invert", command=lambda: self.mass("invert")).pack(side="left")
        self.count_lbl = ttk.Label(btns, text="0 selected")
        self.count_lbl.pack(side="left", padx=12)

        opt = ttk.Frame(self.backup_tab)
        opt.pack(fill="x", padx=6, pady=(0, 8))
        ttk.Checkbutton(opt, text="Full offline backup (needs internet now, none on restore)",
                        variable=self.full).pack(side="left")
        ttk.Checkbutton(opt, text="Include Essential base packages", variable=self.ess).pack(side="left", padx=10)
        self.backup_btn = ttk.Button(opt, text="Create backup...", command=self.start_backup)
        self.backup_btn.pack(side="right")

    def load(self):
        if self.busy_flag:
            return
        self.status.set("Loading installed packages...")

        def work():
            self.q.put(("items", pv.collect(self.showall.get())))

        threading.Thread(target=work, daemon=True).start()

    def refill(self):
        for r in self.tree.get_children():
            self.tree.delete(r)
        src, term = self.src_var.get(), self.search_var.get().strip().lower()
        for idx, it in enumerate(self.items):
            if src != "all" and it["source"] != src:
                continue
            if term and term not in it["name"].lower() and term not in it["desc"].lower():
                continue
            self.tree.insert("", "end", iid=str(idx), values=(
                CHECK if idx in self.checked else UNCHECK, it["source"], it["name"], it["version"], it["desc"]))
        self.update_count()

    def toggle(self, iid):
        idx = int(iid)
        if idx in self.checked:
            self.checked.discard(idx)
        else:
            self.checked.add(idx)
        self.tree.set(iid, "sel", CHECK if idx in self.checked else UNCHECK)
        self.update_count()

    def on_click(self, event):
        if self.tree.identify_region(event.x, event.y) == "cell":
            iid = self.tree.identify_row(event.y)
            if iid:
                self.toggle(iid)
                return "break"

    def on_space(self, event):
        for iid in self.tree.selection():
            self.toggle(iid)

    def mass(self, mode):
        for iid in self.tree.get_children():
            idx = int(iid)
            if mode == "all":
                self.checked.add(idx)
            elif mode == "none":
                self.checked.discard(idx)
            else:
                self.checked.symmetric_difference_update({idx})
            self.tree.set(iid, "sel", CHECK if idx in self.checked else UNCHECK)
        self.update_count()

    def update_count(self):
        self.count_lbl.config(text=f"{len(self.checked)} selected / {len(self.items)} found")

    def start_backup(self):
        selected = [self.items[i] for i in sorted(self.checked)]
        if not selected:
            messagebox.showinfo("ParrotVault", "Select at least one item first.")
            return
        path = filedialog.asksaveasfilename(
            defaultextension=".tar", filetypes=[("Tar archive", "*.tar")],
            initialfile=f"parrotvault-{socket.gethostname()}-{time.strftime('%Y%m%d-%H%M')}.tar")
        if not path:
            return
        offline, ess = self.full.get(), self.ess.get()
        self.set_busy(True)
        self.log(f"Starting backup of {len(selected)} items -> {path}\n")

        def work():
            try:
                with contextlib.redirect_stdout(QWriter(self.q)):
                    out, fails = pv.make_backup(selected, path, offline=offline, include_essential=ess)
                size = os.path.getsize(out) / 1048576
                self.q.put(f"\nDone: {out} ({size:.1f} MB)\n")
                if fails:
                    self.q.put(f"WARNING: {len(fails)} item(s) could not be collected:\n")
                    for f in fails[:40]:
                        self.q.put(f"  - {f}\n")
            except Exception as e:  # noqa: BLE001
                self.q.put(f"\nERROR: {e}\n")
            self.q.put(("done", None))

        threading.Thread(target=work, daemon=True).start()

    # ------------------------------------------------------------ restore tab
    def build_restore_tab(self):
        f = ttk.Frame(self.restore_tab)
        f.pack(fill="x", padx=12, pady=14)
        ttk.Label(f, text="Backup file:").grid(row=0, column=0, sticky="w")
        ttk.Entry(f, textvariable=self.restore_file, width=70).grid(row=0, column=1, padx=6)
        ttk.Button(f, text="Browse...", command=self.browse).grid(row=0, column=2)
        ttk.Label(f, text="Restore:").grid(row=1, column=0, sticky="nw", pady=12)
        sf = ttk.Frame(f)
        sf.grid(row=1, column=1, sticky="w", pady=10)
        for s in pv.SOURCES:
            ttk.Checkbutton(sf, text=s, variable=self.restore_src[s]).pack(side="left", padx=6)
        self.restore_btn = ttk.Button(f, text="Restore now", command=self.start_restore)
        self.restore_btn.grid(row=2, column=1, sticky="w", pady=6)
        ttk.Label(f, foreground="gray", justify="left", wraplength=800,
                  text="Administrator permission will be requested (polkit). Packages are installed from the backup "
                       "without internet when the backup is a full offline one. pip --user packages are installed "
                       "for the administrator account when restoring from the GUI; use the terminal "
                       "(parrotvault restore FILE) to install them for your own user.").grid(
            row=3, column=0, columnspan=3, sticky="w", pady=(18, 0))

    def browse(self):
        p = filedialog.askopenfilename(filetypes=[("ParrotVault backup", "*.tar *.tar.gz"), ("All", "*")])
        if p:
            self.restore_file.set(p)

    def start_restore(self):
        path = self.restore_file.get().strip()
        if not os.path.isfile(path):
            messagebox.showerror("ParrotVault", "Choose a valid backup file.")
            return
        only = ",".join(s for s, v in self.restore_src.items() if v.get())
        if not only:
            messagebox.showinfo("ParrotVault", "Select at least one source.")
            return
        self.set_busy(True)
        self.log(f"Restoring {path} ...\n")
        script = os.path.join(os.path.dirname(os.path.realpath(__file__)), "parrotvault.py")

        def work():
            try:
                p = subprocess.Popen(["pkexec", sys.executable, script, "restore", path, "--only", only],
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
                for line in p.stdout:
                    self.q.put(line)
                p.wait()
                self.q.put(f"\nFinished (exit code {p.returncode}).\n")
            except Exception as e:  # noqa: BLE001
                self.q.put(f"\nERROR: {e}\n")
            self.q.put(("done", None))

        threading.Thread(target=work, daemon=True).start()

    # ------------------------------------------------------------ plumbing
    def set_busy(self, flag):
        self.busy_flag = flag
        state = "disabled" if flag else "normal"
        self.backup_btn.config(state=state)
        self.restore_btn.config(state=state)
        self.status.set("Working... please wait" if flag else "Ready")

    def log(self, s):
        t = self.logbox
        t.configure(state="normal")
        if s.startswith("\r"):  # progress line: overwrite the last line
            t.delete("end-1c linestart", "end-1c")
            s = s[1:]
        t.insert("end", s)
        t.see("end")
        t.configure(state="disabled")

    def poll(self):
        try:
            while True:
                m = self.q.get_nowait()
                if isinstance(m, tuple):
                    kind, data = m
                    if kind == "items":
                        self.items = data
                        self.checked = {i for i in self.checked if i < len(self.items)}
                        self.refill()
                        self.status.set(f"{len(self.items)} items found")
                    elif kind == "done":
                        self.set_busy(False)
                else:
                    self.log(m)
        except queue.Empty:
            pass
        self.after(100, self.poll)


if __name__ == "__main__":
    App().mainloop()
