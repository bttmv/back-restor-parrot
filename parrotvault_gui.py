#!/usr/bin/env python3
"""ParrotVault GUI - GTK3, Arabic / right-to-left.

GTK (Pango) shapes Arabic correctly; tkinter does not, which is why this is not a tkinter app.
"""
import contextlib
import io
import os
import socket
import subprocess
import sys
import threading
import time

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import parrotvault as pv  # noqa: E402

Gtk.Widget.set_default_direction(Gtk.TextDirection.RTL)

SOURCE_LABELS = {"all": "الكل", "apt": "apt (برامج النظام)", "snap": "snap", "flatpak": "flatpak",
                 "pipx": "pipx", "pip": "pip", "npm": "npm"}
DETAIL_LABELS = [("name", "الاسم"), ("version", "الإصدار"), ("source", "المصدر"), ("date", "تاريخ التثبيت"),
                 ("cmd", "ثُبّت بواسطة الأمر"), ("size", "الحجم بعد التثبيت"), ("section", "التصنيف"),
                 ("maintainer", "المطوّر / الناشر"), ("homepage", "الموقع"), ("depends", "يعتمد على")]


def ui(fn, *args):
    """Run fn(*args) on the GTK main thread."""
    GLib.idle_add(lambda: (fn(*args), False)[1])


class QWriter(io.TextIOBase):
    def __init__(self, app):
        self.app = app

    def write(self, s):
        ui(self.app.log, s)
        return len(s)

    def flush(self):
        pass


def esc(s):
    return GLib.markup_escape_text(str(s))


class App(Gtk.Window):
    def __init__(self):
        super().__init__(title=f"ParrotVault {pv.VERSION} - نسخ احتياطي للأدوات والبرامج")
        self.set_default_size(1150, 760)
        self.connect("destroy", Gtk.main_quit)
        self.items = []
        self.busy = False
        self.current_idx = None
        self.restore_path = ""

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin=8)
        self.add(root)
        nb = Gtk.Notebook()
        root.pack_start(nb, True, True, 0)
        nb.append_page(self.build_backup_tab(), Gtk.Label(label="نسخ احتياطي"))
        nb.append_page(self.build_restore_tab(), Gtk.Label(label="استرجاع"))

        # log
        frame = Gtk.Frame(label="سجل العمليات")
        root.pack_start(frame, False, False, 0)
        sw = Gtk.ScrolledWindow()
        sw.set_min_content_height(130)
        self.logview = Gtk.TextView(editable=False, cursor_visible=False, monospace=True,
                                    wrap_mode=Gtk.WrapMode.WORD_CHAR)
        self.logview.set_direction(Gtk.TextDirection.LTR)
        self.logbuf = self.logview.get_buffer()
        self.endmark = self.logbuf.create_mark("end", self.logbuf.get_end_iter(), False)
        sw.add(self.logview)
        frame.add(sw)

        bar = Gtk.Box(spacing=8)
        self.spinner = Gtk.Spinner()
        self.status = Gtk.Label(label="", xalign=0)
        bar.pack_start(self.spinner, False, False, 0)
        bar.pack_start(self.status, True, True, 0)
        root.pack_start(bar, False, False, 0)

        self.show_all()
        self.load()

    # ------------------------------------------------------------ backup tab
    def build_backup_tab(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin=8)

        top = Gtk.Box(spacing=8)
        box.pack_start(top, False, False, 0)
        top.pack_start(Gtk.Label(label="المصدر:"), False, False, 0)
        self.src_combo = Gtk.ComboBoxText()
        for k in ["all"] + pv.SOURCES:
            self.src_combo.append(k, SOURCE_LABELS[k])
        self.src_combo.set_active_id("all")
        top.pack_start(self.src_combo, False, False, 0)
        self.search = Gtk.SearchEntry(placeholder_text="بحث بالاسم أو الوصف...")
        top.pack_start(self.search, True, True, 0)
        self.sys_check = Gtk.CheckButton(label="إظهار أدوات النظام الأصلية أيضاً")
        top.pack_start(self.sys_check, False, False, 0)
        reload_btn = Gtk.Button(label="تحديث")
        reload_btn.connect("clicked", lambda *a: self.load())
        top.pack_start(reload_btn, False, False, 0)

        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        box.pack_start(paned, True, True, 0)

        # list columns: sel, source, name, version, date, idx
        self.store = Gtk.ListStore(bool, str, str, str, str, int)
        self.filter = self.store.filter_new()
        self.filter.set_visible_func(self.visible)
        self.sort = Gtk.TreeModelSort(model=self.filter)
        self.tree = Gtk.TreeView(model=self.sort)
        toggle = Gtk.CellRendererToggle()
        toggle.connect("toggled", self.on_toggled)
        self.tree.append_column(Gtk.TreeViewColumn("✓", toggle, active=0))
        for col, title in ((2, "الأداة / البرنامج"), (1, "المصدر"), (3, "الإصدار"), (4, "تاريخ التثبيت")):
            c = Gtk.TreeViewColumn(title, Gtk.CellRendererText(), text=col)
            c.set_resizable(True)
            c.set_sort_column_id(col)
            self.tree.append_column(c)
        self.tree.get_selection().connect("changed", self.on_select)
        sw = Gtk.ScrolledWindow()
        sw.add(self.tree)
        paned.pack1(sw, True, False)

        # details panel
        dbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.trans_check = Gtk.CheckButton(label="ترجمة الوصف للعربية تلقائياً (يحتاج إنترنت، طلب صغير)")
        self.trans_check.set_active(True)
        dbox.pack_start(self.trans_check, False, False, 0)
        self.details = Gtk.Label(xalign=0, yalign=0, wrap=True, selectable=True, use_markup=True)
        self.details.set_markup("<i>اختر أداة من القائمة لعرض تفاصيلها</i>")
        self.details.set_max_width_chars(60)
        dsw = Gtk.ScrolledWindow()
        dsw.set_min_content_width(380)
        dsw.add(self.details)
        dbox.pack_start(dsw, True, True, 0)
        paned.pack2(dbox, False, False)
        paned.set_position(650)

        btns = Gtk.Box(spacing=6)
        box.pack_start(btns, False, False, 0)
        for text, mode in (("تحديد الكل (المعروض)", "all"), ("إلغاء التحديد", "none"), ("عكس التحديد", "invert")):
            b = Gtk.Button(label=text)
            b.connect("clicked", lambda w, m=mode: self.mass(m))
            btns.pack_start(b, False, False, 0)
        self.count_lbl = Gtk.Label(label="0 محدّد")
        btns.pack_start(self.count_lbl, False, False, 12)

        opts = Gtk.Box(spacing=12)
        box.pack_start(opts, False, False, 0)
        self.full_check = Gtk.CheckButton(label="نسخة كاملة تعمل بدون إنترنت (تحتاج إنترنت الآن مرة واحدة فقط)")
        self.full_check.set_active(True)
        opts.pack_start(self.full_check, False, False, 0)
        self.ess_check = Gtk.CheckButton(label="تضمين حزم النظام الأساسية (أكبر حجماً)")
        opts.pack_start(self.ess_check, False, False, 0)
        self.split_check = Gtk.CheckButton(label="ملف مستقل لكل أداة")
        self.split_check.set_active(True)
        opts.pack_start(self.split_check, False, False, 0)
        self.backup_btn = Gtk.Button(label="إنشاء النسخة الاحتياطية...")
        self.backup_btn.get_style_context().add_class("suggested-action")
        self.backup_btn.connect("clicked", self.start_backup)
        opts.pack_end(self.backup_btn, False, False, 0)

        # connect filter signals only after every widget they touch exists
        self.src_combo.connect("changed", lambda *a: self.filter.refilter())
        self.search.connect("search-changed", lambda *a: self.filter.refilter())
        self.sys_check.connect("toggled", lambda *a: self.load())
        return box

    def visible(self, model, it, data=None):
        src = self.src_combo.get_active_id() or "all"
        if src != "all" and model[it][1] != src:
            return False
        term = self.search.get_text().strip().lower()
        if term:
            idx = model[it][5]
            item = self.items[idx] if idx < len(self.items) else {}
            return term in model[it][2].lower() or term in item.get("desc", "").lower()
        return True

    def load(self):
        if self.busy:
            return
        mode = "system" if self.sys_check.get_active() else "user"
        self.status.set_text("جارٍ قراءة الأدوات المثبّتة...")
        self.spinner.start()

        def work():
            items = pv.collect(mode)
            ui(self.fill, items, mode)

        threading.Thread(target=work, daemon=True).start()

    def fill(self, items, mode):
        self.items = items
        self.store.clear()
        for idx, it in enumerate(items):
            self.store.append([False, it["source"], it["name"], it["version"], it.get("date", "")[:10], idx])
        self.spinner.stop()
        self.update_count()
        if items:
            what = "أداة (تشمل أدوات النظام)" if mode == "system" else "أداة مثبّتة بعد تثبيت النظام"
            self.status.set_text(f"تم العثور على {len(items)} {what}")
        else:
            self.status.set_text("لم أجد أدوات مثبّتة بعد تثبيت النظام. "
                                 "فعّل «إظهار أدوات النظام الأصلية أيضاً» إن أردت رؤيتها.")

    def on_toggled(self, cell, path):
        idx = self.sort[path][5]
        self.store[idx][0] = not self.store[idx][0]
        self.update_count()

    def mass(self, mode):
        shown = [row[5] for row in self.filter]  # only what is currently visible
        for idx in shown:
            if mode == "all":
                self.store[idx][0] = True
            elif mode == "none":
                self.store[idx][0] = False
            else:
                self.store[idx][0] = not self.store[idx][0]
        self.update_count()

    def update_count(self):
        n = sum(1 for r in self.store if r[0])
        self.count_lbl.set_text(f"{n} محدّد من {len(self.items)}")

    # ------------------------------------------------------------ details (Arabic)
    def on_select(self, selection):
        model, it = selection.get_selected()
        if it is None:
            return
        idx = model[it][5]
        self.current_idx = idx
        self.details.set_markup("<i>جارٍ تحميل التفاصيل...</i>")
        translate = self.trans_check.get_active()

        def work():
            d = pv.get_details(self.items[idx])
            ui(self.show_details, idx, d, None, translate)
            if translate and d.get("description"):
                errs = []
                ar = pv.translate_ar(d["description"], errors=errs)
                ui(self.show_details, idx, d, ar, False, " | ".join(errs))

        threading.Thread(target=work, daemon=True).start()

    def show_details(self, idx, d, arabic, pending, err=""):
        if idx != self.current_idx:  # the user already selected something else
            return
        lines = []
        for key, label in DETAIL_LABELS:
            if d.get(key):
                lines.append(f"<b>{label}:</b> {esc(d[key])}")
        desc = d.get("description", "")
        lines.append("")
        if arabic:
            lines += ["<b>الوصف:</b>", esc(arabic), "",
                      "<small><b>الوصف الأصلي (English):</b></small>", f"<small>{esc(desc)}</small>"]
        else:
            lines.append("<b>الوصف:</b>" + (" <i>(جارٍ الترجمة...)</i>" if pending else ""))
            lines.append(esc(desc) if desc else "<i>لا يوجد وصف</i>")
            if not pending and desc and self.trans_check.get_active():
                lines += ["", "<small><i>تعذّرت الترجمة، والوصف بالإنجليزية.</i></small>"]
                if err:
                    lines.append(f"<small>السبب: {esc(err)}</small>")
                lines.append("<small>للتشخيص شغّل في الطرفية: parrotvault translate-test</small>")
        self.details.set_markup("\n".join(lines))

    # ------------------------------------------------------------ backup
    def start_backup(self, *a):
        selected = [self.items[r[5]] for r in self.store if r[0]]
        if not selected:
            self.message("اختر أداة واحدة على الأقل أولاً.")
            return
        split = self.split_check.get_active()
        stamp = f"parrotvault-{socket.gethostname()}-{time.strftime('%Y%m%d-%H%M')}"
        if split:
            dlg = Gtk.FileChooserDialog(title="اختر المجلد الذي ستُحفظ فيه ملفات الأدوات", parent=self,
                                        action=Gtk.FileChooserAction.SELECT_FOLDER)
            dlg.add_buttons("إلغاء", Gtk.ResponseType.CANCEL, "اختيار", Gtk.ResponseType.OK)
        else:
            dlg = Gtk.FileChooserDialog(title="مكان حفظ النسخة الاحتياطية", parent=self,
                                        action=Gtk.FileChooserAction.SAVE)
            dlg.add_buttons("إلغاء", Gtk.ResponseType.CANCEL, "حفظ", Gtk.ResponseType.OK)
            dlg.set_do_overwrite_confirmation(True)
            dlg.set_current_name(stamp + ".run")
        resp = dlg.run()
        path = dlg.get_filename()
        dlg.destroy()
        if resp != Gtk.ResponseType.OK or not path:
            return
        if split:
            path = os.path.join(path, stamp)  # a new sub-folder holds one .run file per tool
        offline, ess = self.full_check.get_active(), self.ess_check.get_active()
        self.set_busy(True)
        self.log(f"بدء النسخ الاحتياطي لـ {len(selected)} عنصر ...\n")

        def work():
            try:
                with contextlib.redirect_stdout(QWriter(self)):
                    if split:
                        results = pv.make_split_backups(selected, path, offline=offline, include_essential=ess)
                    else:
                        out, fails = pv.make_backup(selected, path, offline=offline, include_essential=ess, fmt="run")
                if split:
                    ui(self.log, pv.split_summary(results, path) + "\n")
                else:
                    size = os.path.getsize(out) / 1048576
                    ui(self.log, f"\nتم: {out} ({size:.1f} MB)\n")
                    if fails:
                        ui(self.log, f"تنبيه: تعذّر جمع {len(fails)} عنصر:\n" + "".join(f"  - {x}\n" for x in fails[:40]))
                ui(self.log, "للتثبيت على أي جهاز: اضغط على ملف الأداة ضغطتين واختر «تشغيل في الطرفية».\n")
            except Exception as e:  # noqa: BLE001
                ui(self.log, f"\nخطأ: {e}\n")
            ui(self.set_busy, False)

        threading.Thread(target=work, daemon=True).start()

    # ------------------------------------------------------------ restore tab
    def build_restore_tab(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin=16)
        row = Gtk.Box(spacing=8)
        box.pack_start(row, False, False, 0)
        row.pack_start(Gtk.Label(label="ملف النسخة:"), False, False, 0)
        self.restore_lbl = Gtk.Label(label="(لم يتم الاختيار)", xalign=0, selectable=True)
        row.pack_start(self.restore_lbl, True, True, 0)
        b = Gtk.Button(label="اختيار ملف...")
        b.connect("clicked", self.browse)
        row.pack_start(b, False, False, 0)

        srow = Gtk.Box(spacing=12)
        box.pack_start(srow, False, False, 0)
        srow.pack_start(Gtk.Label(label="استرجاع:"), False, False, 0)
        self.restore_src = {}
        for s in pv.SOURCES:
            c = Gtk.CheckButton(label=s)
            c.set_active(True)
            self.restore_src[s] = c
            srow.pack_start(c, False, False, 0)

        self.restore_btn = Gtk.Button(label="استرجاع الآن")
        self.restore_btn.get_style_context().add_class("suggested-action")
        self.restore_btn.connect("clicked", self.start_restore)
        box.pack_start(self.restore_btn, False, False, 0)
        note = Gtk.Label(xalign=0, wrap=True, label=(
            "سيُطلب إذن المدير (كلمة المرور). النسخة الكاملة تُثبَّت بدون إنترنت.\n"
            "بدلاً من ذلك يمكنك الضغط على ملف .run ضغطتين مباشرة من مدير الملفات.\n"
            "حزم pip من نوع --user تُثبَّت لحساب المدير عند الاسترجاع من هذه الواجهة."))
        box.pack_start(note, False, False, 0)
        return box

    def browse(self, *a):
        dlg = Gtk.FileChooserDialog(title="اختر ملف النسخة الاحتياطية", parent=self,
                                    action=Gtk.FileChooserAction.OPEN)
        dlg.add_buttons("إلغاء", Gtk.ResponseType.CANCEL, "فتح", Gtk.ResponseType.OK)
        if dlg.run() == Gtk.ResponseType.OK:
            self.restore_path = dlg.get_filename()
            self.restore_lbl.set_text(self.restore_path)
        dlg.destroy()

    def start_restore(self, *a):
        if not self.restore_path or not os.path.isfile(self.restore_path):
            self.message("اختر ملف نسخة احتياطية صالحاً أولاً.")
            return
        only = ",".join(s for s, c in self.restore_src.items() if c.get_active())
        if not only:
            self.message("اختر مصدراً واحداً على الأقل.")
            return
        self.set_busy(True)
        self.log(f"استرجاع {self.restore_path} ...\n")
        script = os.path.join(os.path.dirname(os.path.realpath(__file__)), "parrotvault.py")
        path = self.restore_path

        def work():
            try:
                p = subprocess.Popen(["pkexec", sys.executable, script, "restore", path, "--only", only],
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
                for line in p.stdout:
                    ui(self.log, line)
                p.wait()
                ui(self.log, f"\nانتهى (رمز الخروج {p.returncode}).\n")
            except Exception as e:  # noqa: BLE001
                ui(self.log, f"\nخطأ: {e}\n")
            ui(self.set_busy, False)

        threading.Thread(target=work, daemon=True).start()

    # ------------------------------------------------------------ plumbing
    def set_busy(self, flag):
        self.busy = flag
        self.backup_btn.set_sensitive(not flag)
        self.restore_btn.set_sensitive(not flag)
        if flag:
            self.spinner.start()
            self.status.set_text("جارٍ العمل... الرجاء الانتظار")
        else:
            self.spinner.stop()
            self.status.set_text("جاهز")

    def log(self, s):
        buf = self.logbuf
        if s.startswith("\r"):  # progress line: overwrite the last line
            end = buf.get_end_iter()
            start = end.copy()
            start.set_line_offset(0)
            buf.delete(start, end)
            s = s[1:]
        buf.insert(buf.get_end_iter(), s)
        buf.move_mark(self.endmark, buf.get_end_iter())
        self.logview.scroll_mark_onscreen(self.endmark)

    def message(self, text):
        dlg = Gtk.MessageDialog(parent=self, flags=0, message_type=Gtk.MessageType.INFO,
                                buttons=Gtk.ButtonsType.OK, text=text)
        dlg.run()
        dlg.destroy()


if __name__ == "__main__":
    App()
    Gtk.main()
