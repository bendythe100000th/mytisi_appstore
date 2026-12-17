#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Мытищи — магазин приложений для Arch Linux (GTK3).
Репозитории: pacman (установка через polkit/pkexec).
AUR: собственный конвейер — поиск (RPC API) → рекурсивное разрешение
зависимостей → сборка (makepkg от пользователя) → pkexec pacman -U."""

import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
import urllib.parse
import urllib.request

import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, GLib, Gdk, Pango

APP_ID = "ru.mytishchi.Store"
PACMAN = shutil.which("pacman")
PKEXEC = shutil.which("pkexec")

BUILD_ROOT = os.path.expanduser("~/.cache/mytishchi/builds")
AUR_RPC_SEARCH = "https://aur.archlinux.org/rpc/?v=5&type=search&by=name&arg="
AUR_RPC_INFO = "https://aur.archlinux.org/rpc/?v=5&type=info&arg[]="
AUR_SNAPSHOT = "https://aur.archlinux.org/cgit/aur.git/snapshot/{}.tar.gz"
RE_PERCENT = re.compile(r"(\d+)%")
MAX_BUILD_DEPTH = 10


# --------------------------------------------------------------------------- #
#  Модель пакета
# --------------------------------------------------------------------------- #
class Package:
    def __init__(self, name, repo, version, description=""):
        self.name = name
        self.repo = repo          # core / extra / multilib / aur / installed
        self.version = version
        self.description = description
        self.installed = False

    @property
    def is_aur(self):
        return self.repo.lower() == "aur"


class AurError(Exception):
    pass


# --------------------------------------------------------------------------- #
#  Базовые запуски команд
# --------------------------------------------------------------------------- #
def run(cmd, timeout=3600, cwd=None):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=timeout, cwd=cwd)
        return p.returncode, p.stdout + p.stderr
    except FileNotFoundError:
        return 127, ""
    except subprocess.TimeoutExpired:
        return 124, ""


def stream_run(cmd, on_output, cwd=None):
    """Потоковое выполнение; шлёт проценты из вывода (-1 = идёт процесс)."""
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True,
                                bufsize=1, cwd=cwd)
    except FileNotFoundError:
        on_output(1, "")
        return
    for line in proc.stdout:
        m = RE_PERCENT.search(line)
        if m:
            on_output(-1, int(m.group(1)))
    proc.wait()
    on_output(proc.returncode, "")


# --------------------------------------------------------------------------- #
#  pacman: репозитории и установленные пакеты
# --------------------------------------------------------------------------- #
def list_installed():
    pkgs = {}
    for cmd in (["pacman", "-Qn"], ["pacman", "-Qm"]):
        code, out = run(cmd)
        if code == 0:
            for line in out.splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[0] not in pkgs:
                    repo = "installed" if cmd[1] == "-Qn" else "aur"
                    p = Package(parts[0], repo, parts[1])
                    p.installed = True
                    pkgs[parts[0]] = p
    return pkgs


def repo_search(query):
    results = {}
    code, out = run(["pacman", "-Ss", query])
    if code == 0:
        block = None
        for line in out.splitlines():
            if "/" in line and line[0].isalnum():
                repo, _, rest = line.partition("/")
                name, _, version = rest.partition(" ")
                block = Package(name, repo, version.strip(" []"))
                results.setdefault(name, block)
            elif block and line.startswith("    "):
                block.description = line.strip()
    return results


def is_installed(name):
    return run(["pacman", "-Qi", name])[0] == 0


def refresh_db():
    run([PKEXEC, "pacman", "-Sy"])


# --------------------------------------------------------------------------- #
#  AUR: поиск, PKGBUILD, сборка, зависимости
# --------------------------------------------------------------------------- #
def aur_search(query):
    """Поиск через официальный RPC API AUR."""
    url = AUR_RPC_SEARCH + urllib.parse.quote(query)
    try:
        with urllib.request.urlopen(url, timeout=20) as r:
            data = json.loads(r.read().decode())
    except (OSError, ValueError):
        return []
    pkgs = []
    for item in data.get("results", []):
        pkgs.append(Package(item["Name"], "aur",
                            item.get("Version", ""),
                            item.get("Description", "")))
    return pkgs


def aur_info(name):
    """Метаданные пакета AUR через RPC API (type=info)."""
    url = AUR_RPC_INFO + urllib.parse.quote(name)
    try:
        with urllib.request.urlopen(url, timeout=20) as r:
            data = json.loads(r.read().decode())
    except (OSError, ValueError):
        return None
    results = data.get("results", [])
    if not results:
        return None
    item = results[0]
    return Package(item["Name"], "aur", item.get("Version", ""),
                   item.get("Description", ""))


def aur_fetch(build_dir, name):
    """Скачать snapshot с PKGBUILD и распаковать в build_dir."""
    os.makedirs(BUILD_ROOT, exist_ok=True)
    tmp = tempfile.mktemp(suffix=".tar.gz", dir=BUILD_ROOT)
    try:
        urllib.request.urlretrieve(AUR_SNAPSHOT.format(name), tmp)
        with tarfile.open(tmp) as tf:
            # filter='data' блокирует опасные пути в архиве (Python 3.12+)
            try:
                tf.extractall(BUILD_ROOT, filter="data")
            except TypeError:
                tf.extractall(BUILD_ROOT)
    except Exception as e:            # noqa: BLE001 — ошибки сети/архива любые
        return False, str(e)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    extracted = os.path.join(BUILD_ROOT, name)
    if os.path.exists(build_dir):
        shutil.rmtree(build_dir)
    if not os.path.isdir(extracted):
        return False, "в архиве не найдена папка пакета"
    shutil.move(extracted, build_dir)
    return True, ""


def parse_srcinfo(build_dir):
    """Зависимости и описание из .SRCINFO (генерирует сам makepkg)."""
    code, out = run(["makepkg", "--printsrcinfo"], cwd=build_dir)
    if code != 0:
        return "", set()
    desc, deps = "", set()
    for line in out.splitlines():
        stripped = line.strip()
        if stripped.startswith("pkgdesc = "):
            desc = stripped.split("=", 1)[1].strip()
        elif stripped.startswith(("depends = ", "makedepends = ",
                                  "checkdepends = ")):
            value = stripped.split("=", 1)[1].strip()
            if value:
                deps.add(value)
    return desc, deps


def missing_deps(deps):
    """pacman -T возвращает код 127 и перечисляет недостающие пакеты."""
    if not deps:
        return []
    code, out = run(["pacman", "-T"] + sorted(deps))
    if code == 0:
        return []
    return out.split()


def dep_name(dep):
    """'gtk3>=3.24' -> 'gtk3' — убирает ограничения версий."""
    m = re.match(r"([^<>=]+)", dep.strip())
    return m.group(1).strip() if m else dep.strip()


def repo_has(name):
    """Есть ли пакет в официальных репозиториях."""
    return run(["pacman", "-Si", name])[0] == 0


def find_built(build_dir):
    """Самый свежий собранный файл пакета в директории сборки."""
    if not os.path.isdir(build_dir):
        return None
    files = [f for f in os.listdir(build_dir)
             if f.endswith(".pkg.tar.zst") or f.endswith(".pkg.tar.xz")]
    if not files:
        return None
    files.sort(key=lambda f: os.path.getmtime(os.path.join(build_dir, f)),
               reverse=True)
    return os.path.join(build_dir, files[0])


def collect_build_plan(root_names, max_depth=MAX_BUILD_DEPTH):
    """Рекурсивно разрешает AUR-зависимости.

    Обходит дерево зависимостей в глубину, для каждого AUR-пакета
    скачивает PKGBUILD и читает его зависимости через makepkg.
    Возвращает:
      aur_order  — AUR-пакеты в порядке сборки (зависимости раньше);
      repo_deps  — недостающие зависимости из репозиториев (с версиями),
                   чтобы поставить их одной командой pkexec pacman -S.
    """
    aur_order = []
    repo_deps = []
    visited = set()

    def visit(name, depth):
        if depth > max_depth:
            raise AurError(f"слишком глубокая цепочка зависимостей ({name})")
        if name in visited:
            return          # уже собран или обходится — пропускаем
        visited.add(name)

        build_dir = os.path.join(BUILD_ROOT, name)
        ok, err = aur_fetch(build_dir, name)
        if not ok:
            raise AurError(f"PKGBUILD для {name}: {err}")

        aur_pkg = aur_info(name)
        if aur_pkg is None:
            raise AurError(f"{name} не найден в AUR")
        desc, deps = parse_srcinfo(build_dir)
        if desc:
            aur_pkg.description = desc

        # pacman -T вернул только недостающее; разделяем: репо или AUR
        for dep in missing_deps(deps):
            dep_base = dep_name(dep)
            if repo_has(dep_base):
                repo_deps.append(dep)
            else:
                visit(dep_base, depth + 1)

        aur_order.append(aur_pkg)   # post-order: после своих зависимостей

    for name in root_names:
        visit(name, 0)
    return aur_order, sorted(set(repo_deps))


# --------------------------------------------------------------------------- #
#  Иконки из desktop-файлов
# --------------------------------------------------------------------------- #
class IconProvider:
    def __init__(self):
        self.cache = {}
        self.theme = Gtk.IconTheme.get_default()

    def get_icon(self, pkg, size=Gtk.IconSize.DND):
        if pkg.name in self.cache:
            return self.cache[pkg.name]
        name = self._desktop_icon_name(pkg)
        image = Gtk.Image()
        if name:
            if os.path.isabs(name) and os.path.exists(name):
                image.set_from_file(name)
            elif self.theme.has_icon(name):
                image.set_from_icon_name(name, size)
            else:
                image.set_from_icon_name("package-x-generic-symbolic", size)
        else:
            image.set_from_icon_name("package-x-generic-symbolic", size)
        self.cache[pkg.name] = image
        return image

    def _desktop_icon_name(self, pkg):
        if not pkg.installed:
            return None
        code, out = run(["pacman", "-Ql", pkg.name])
        if code != 0:
            return None
        desktops = [l.split("  ", 1)[1] for l in out.splitlines()
                    if l.endswith(".desktop") and "  " in l]
        for path in desktops[:5]:
            try:
                with open(path, encoding="utf-8", errors="ignore") as f:
                    section = False
                    for line in f:
                        line = line.strip()
                        if line == "[Desktop Entry]":
                            section = True
                            continue
                        if line.startswith("["):
                            section = False
                        if section and line.startswith("Icon="):
                            return line.split("=", 1)[1].strip()
            except OSError:
                continue
        return None


# --------------------------------------------------------------------------- #
#  Окно
# --------------------------------------------------------------------------- #
class MytishchiWindow(Gtk.ApplicationWindow):
    SECTIONS = [
        ("Установленные", "applications-system-symbolic"),
        ("Репозитории", "system-software-symbolic"),
        ("AUR", "application-x-addon-symbolic"),
    ]

    def __init__(self, app):
        super().__init__(application=app, title="Мытищи")
        self.set_default_size(1000, 660)
        self._op_running = False
        self.icons = IconProvider()

        header = Gtk.HeaderBar()
        header.set_show_close_button(True)
        header.set_title("Мытищи")
        header.set_subtitle("Магазин приложений Arch Linux")
        self.set_titlebar(header)

        self.search_entry = Gtk.SearchEntry()
        self.search_entry.set_placeholder_text("Поиск пакетов…")
        self.search_entry.connect("search-changed", self.on_search_changed)
        header.pack_start(self.search_entry)

        btn_refresh = Gtk.Button.new_from_icon_name("view-refresh-symbolic",
                                                    Gtk.IconSize.BUTTON)
        btn_refresh.set_tooltip_text("Обновить базы пакетов")
        btn_refresh.connect("clicked", self.on_refresh_db)
        header.pack_end(btn_refresh)

        btn_upgrade = Gtk.Button.new_from_icon_name("software-update-symbolic",
                                                    Gtk.IconSize.BUTTON)
        btn_upgrade.set_tooltip_text("Обновить пакеты из репозиториев")
        btn_upgrade.connect("clicked", self.on_upgrade_all)
        header.pack_end(btn_upgrade)

        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        paned.set_position(230)
        self.add(paned)

        sidebar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                          border_width=10)
        self.listbox = Gtk.ListBox()
        self.listbox.set_selection_mode(Gtk.SelectionMode.SINGLE)

        self.section_names = [s[0] for s in self.SECTIONS]
        self.stack = Gtk.Stack()
        self.stack.set_transition_type(Gtk.StackTransitionType.SLIDE_LEFT_RIGHT)
        self.views = {}
        for title, icon in self.SECTIONS:
            row = Gtk.ListBoxRow()
            box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8,
                          border_width=8)
            box.add(Gtk.Image.new_from_icon_name(icon, Gtk.IconSize.MENU))
            box.add(Gtk.Label(label=title, xalign=0))
            row.add(box)
            self.listbox.add(row)
            page = self._make_list_page()
            self.views[title] = page
            self.stack.add_named(page["outer"], title)   # ← виджет, не словарь

        self.listbox.connect("row-selected", self.on_section_selected)
        sidebar.pack_start(self.listbox, False, False, 0)

        self.status_label = Gtk.Label(label="Готово", xalign=0, wrap=True)
        self.status_label.get_style_context().add_class("dim-label")
        self.progressbar = Gtk.ProgressBar(show_text=True, text="")
        self.progressbar.set_no_show_all(True)
        sidebar.pack_end(self.progressbar, False, False, 0)
        sidebar.pack_end(self.status_label, False, False, 0)

        paned.add1(sidebar)
        paned.add2(self.stack)
        self.selected_section = self.section_names[0]
        self.listbox.select_row(self.listbox.get_row_at_index(0))

    # --------------------------------------------------------------- #
    def _make_list_page(self):
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        scroll = Gtk.ScrolledWindow()
        listbox = Gtk.ListBox()
        listbox.set_selection_mode(Gtk.SelectionMode.SINGLE)
        listbox.connect("row-selected", self.on_pkg_selected)
        scroll.add(listbox)
        outer.pack_start(scroll, True, True, 0)
        slot = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        outer.pack_start(slot, False, False, 0)
        # outer — виджет, который пойдёт в Gtk.Stack
        return {"outer": outer, "list": listbox, "slot": slot,
                "details": None, "pkgs": []}

    def _fill_list(self, page, pkgs):
        for child in page["list"].get_children():
            page["list"].remove(child)
        page["pkgs"] = pkgs
        for pkg in pkgs:
            page["list"].add(self._make_pkg_row(pkg))
        self._clear_details(page)
        page["list"].show_all()

    def _clear_details(self, page):
        if page["details"] is not None:
            page["slot"].remove(page["details"])
            page["details"] = None

    def _make_pkg_row(self, pkg):
        row = Gtk.ListBoxRow(activatable=True)
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12,
                      border_width=10)
        box.pack_start(self.icons.get_icon(pkg), False, False, 0)

        vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        name_label = Gtk.Label(xalign=0)
        name_label.set_markup(
            f"<b>{GLib.markup_escape_text(pkg.name)}</b>  "
            f"<span foreground='gray'>{GLib.markup_escape_text(pkg.version)}</span>")
        name_label.set_ellipsize(Pango.EllipsizeMode.END)
        desc = Gtk.Label(label=pkg.description or "(без описания)", xalign=0)
        desc.set_ellipsize(Pango.EllipsizeMode.END)
        desc.get_style_context().add_class("dim-label")
        vbox.pack_start(name_label, False, False, 0)
        vbox.pack_start(desc, False, False, 0)
        box.pack_start(vbox, True, True, 0)

        repo_label = Gtk.Label(xalign=0)
        repo_label.set_markup(
            f"<small><span foreground='steelblue'>{pkg.repo}</span></small>")
        box.pack_start(repo_label, False, False, 0)

        if pkg.installed:
            box.pack_start(Gtk.Image.new_from_icon_name(
                "object-select-symbolic", Gtk.IconSize.MENU), False, False, 0)
        row.add(box)
        row.pkg = pkg
        return row

    # --------------------------------------------------------------- #
    #  Загрузка разделов и поиск
    # --------------------------------------------------------------- #
    def load_installed(self):
        pkgs = sorted(list_installed().values(), key=lambda p: p.name)
        self._fill_list(self.views["Установленные"], pkgs)
        self.set_status(f"Установлено пакетов: {len(pkgs)}")

    def load_section(self, section):
        if section == "AUR":
            self._fill_list(self.views["AUR"], [])
            self.set_status("Введите запрос в поиске — результаты AUR появятся здесь")
            return
        results = {}
        code, out = run(["pacman", "-Sl"])
        if code == 0:
            for line in out.splitlines()[:300]:
                parts = line.split(None, 3)
                if len(parts) >= 3:
                    results[parts[1]] = Package(parts[1], parts[0], parts[2])
        pkgs = sorted(results.values(), key=lambda p: p.name)
        for pkg in pkgs:
            pkg.installed = is_installed(pkg.name)
        self._fill_list(self.views[section], pkgs)
        self.set_status(f"Показано: {len(pkgs)}")

    def on_section_selected(self, listbox, row):
        if row is None:
            return
        title = self.section_names[listbox.get_children().index(row)]
        self.selected_section = title
        self.stack.set_visible_child_name(title)
        if title == "Установленные":
            self.load_installed()
        else:
            self.set_status(f"Загружаю {title}…")
            threading.Thread(target=lambda: GLib.idle_add(
                self.load_section, title), daemon=True).start()

    def on_search_changed(self, entry):
        query = entry.get_text().strip()
        if len(query) < 2:
            return
        threading.Thread(target=self._do_search, args=(query,),
                         daemon=True).start()

    def _do_search(self, query):
        repo = repo_search(query)
        aur = aur_search(query)

        def apply():
            repo_pkgs = sorted(repo.values(), key=lambda p: p.name)[:80]
            aur_pkgs = sorted(aur, key=lambda p: p.name)[:50]
            for pkg in repo_pkgs + aur_pkgs:
                pkg.installed = is_installed(pkg.name)
            self._fill_list(self.views["Репозитории"], repo_pkgs)
            self._fill_list(self.views["AUR"], aur_pkgs)
            if repo_pkgs:
                self.stack.set_visible_child_name("Репозитории")
            elif aur_pkgs:
                self.stack.set_visible_child_name("AUR")
            self.set_status(f"Найдено: {len(repo_pkgs)} в репозиториях, "
                            f"{len(aur_pkgs)} в AUR («{query}»)")
            return False
        GLib.idle_add(apply)

    def on_refresh_db(self, button):
        self.set_status("Обновляю базы пакетов…")
        threading.Thread(target=self._do_refresh_db, daemon=True).start()

    def _do_refresh_db(self):
        refresh_db()
        GLib.idle_add(self.load_installed)

    def on_upgrade_all(self, button):
        if self._op_running:
            return
        self._op_running = True
        self.set_status("Обновление пакетов из репозиториев…")
        threading.Thread(target=self._do_upgrade, daemon=True).start()

    def _do_upgrade(self):
        stream_run([PKEXEC, "pacman", "-Syu", "--noconfirm"], self._stream_cb)
        GLib.idle_add(self._after_upgrade)

    def _after_upgrade(self):
        self._op_running = False
        self.set_progress(0.0, visible=False)
        self.load_installed()
        return False

    # --------------------------------------------------------------- #
    #  Панель деталей
    # --------------------------------------------------------------- #
    def on_pkg_selected(self, listbox, row):
        if row is None:
            return
        page = self.views[self.selected_section]
        self._clear_details(page)
        details = self._build_details(row.pkg)
        page["details"] = details
        page["slot"].pack_start(details, False, False, 0)
        details.show_all()

    def _build_details(self, pkg):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      border_width=12)

        hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        hbox.pack_start(self.icons.get_icon(pkg, Gtk.IconSize.DIALOG),
                        False, False, 0)
        title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        title = Gtk.Label(xalign=0)
        title.set_markup(f"<span size='x-large'><b>"
                         f"{GLib.markup_escape_text(pkg.name)}</b></span>")
        subtitle = Gtk.Label(xalign=0)
        state = "установлен" if pkg.installed else "не установлен"
        subtitle.set_markup(
            f"<span foreground='gray'>{pkg.repo} · {pkg.version} · {state}</span>")
        title_box.pack_start(title, False, False, 0)
        title_box.pack_start(subtitle, False, False, 0)
        hbox.pack_start(title_box, True, True, 0)
        box.pack_start(hbox, False, False, 0)

        desc = Gtk.Label(xalign=0, wrap=True)
        desc.set_text(pkg.description or "(описание недоступно)")
        desc.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        box.pack_start(desc, False, False, 0)

        if pkg.is_aur and not pkg.installed:
            note = Gtk.Label(xalign=0, wrap=True)
            note.set_markup("<small><span foreground='orange'>"
                            "AUR-пакет будет собран из PKGBUILD (makepkg), "
                            "затем установлен через polkit. "
                            "Зависимости разрешатся автоматически, "
                            "в том числе из AUR.</span></small>")
            box.pack_start(note, False, False, 0)

        btn = Gtk.Button()
        btn.set_label("Удалить" if pkg.installed else "Установить")
        btn.get_style_context().add_class(
            "destructive-action" if pkg.installed else "suggested-action")
        btn.set_sensitive(not self._op_running)
        btn.connect("clicked", self.on_action_clicked, pkg)
        box.pack_start(btn, False, False, 0)
        box.btn = btn
        return box

    # --------------------------------------------------------------- #
    #  Установка / удаление
    # --------------------------------------------------------------- #
    def on_action_clicked(self, button, pkg):
        if self._op_running:
            return
        self._op_running = True
        button.set_sensitive(False)
        if pkg.installed:
            self.set_status(f"Удаление {pkg.name}…")
            threading.Thread(target=self._remove_stream, args=(pkg,),
                             daemon=True).start()
        elif pkg.is_aur:
            self.set_status(f"AUR {pkg.name}: разрешаю зависимости…")
            threading.Thread(target=self._aur_pipeline, args=(pkg,),
                             daemon=True).start()
        else:
            self.set_status(f"Установка {pkg.name}…")
            threading.Thread(target=self._install_stream, args=(pkg,),
                             daemon=True).start()

    # --- репозитории: pkexec + потоковый прогресс ---------------------- #
    def _install_stream(self, pkg):
        stream_run([PKEXEC, "pacman", "-S", "--noconfirm", pkg.name],
                   self._stream_cb)
        GLib.idle_add(self._after_operation, pkg, "Установка")

    def _remove_stream(self, pkg):
        stream_run([PKEXEC, "pacman", "-Rns", "--noconfirm", pkg.name],
                   self._stream_cb)
        GLib.idle_add(self._after_operation, pkg, "Удаление")

    def _stream_cb(self, code, payload):
        def apply():
            if code == -1:
                self.set_progress(payload / 100.0, visible=True,
                                  text=f"{payload}%")
            else:
                self.set_progress(0.0, visible=False)
            return False
        GLib.idle_add(apply)

    # --- AUR: поиск → разрешение зависимостей → сборка → pkexec -U ----- #
    def _aur_pipeline(self, pkg):
        """Схема: поиск (RPC) → рекурсивное разрешение зависимостей →
        building (makepkg) → pkexec pacman -U готового пакета."""
        try:
            aur_order, repo_deps = collect_build_plan([pkg.name])
        except AurError as e:
            GLib.idle_add(self._after_operation, pkg, f"Ошибка: {e}")
            return

        if len(aur_order) > 1:
            chain = " → ".join(p.name for p in aur_order)
            self._stage(f"AUR: цепочка сборки: {chain}")

        # 1. Недостающие зависимости из репозиториев — одной командой
        if repo_deps:
            self._stage(f"AUR: зависимости из репозиториев: "
                        f"{', '.join(repo_deps)}")
            code, out = run([PKEXEC, "pacman", "-S", "--noconfirm"] + repo_deps)
            if code != 0:
                tail = out.strip().splitlines()[-3:] if out else []
                GLib.idle_add(self._after_operation, pkg,
                              "Ошибка зависимостей: " + " | ".join(tail))
                return

        # 2. Building каждого AUR-пакета в порядке зависимостей
        for aur_pkg in aur_order:
            build_dir = os.path.join(BUILD_ROOT, aur_pkg.name)
            path = find_built(build_dir)
            if path is None:            # не собрали раньше — собираем
                self._stage(f"AUR {aur_pkg.name}: сборка (makepkg)…")
                stream_run(["makepkg", "-f", "--noconfirm"],
                           self._stream_cb, cwd=build_dir)
                path = find_built(build_dir)
            if path is None:
                GLib.idle_add(self._after_operation, pkg,
                              f"Ошибка: makepkg не собрал {aur_pkg.name}")
                return

            # 3. Установка готового файла — сразу после сборки, чтобы
            #    следующий пакет в цепочке увидел зависимость установленной
            self._stage(f"AUR {aur_pkg.name}: установка "
                        f"{os.path.basename(path)}…")
            code, out = run([PKEXEC, "pacman", "-U", "--noconfirm", path])
            if code != 0:
                tail = out.strip().splitlines()[-3:] if out else []
                GLib.idle_add(self._after_operation, pkg,
                              f"Ошибка установки {aur_pkg.name}: "
                              + " | ".join(tail))
                return

        GLib.idle_add(self._after_operation, pkg, "Установка")

    def _stage(self, text):
        GLib.idle_add(self.set_status, text)

    # --- завершение операции ------------------------------------------- #
    def _after_operation(self, pkg, action):
        self._op_running = False
        self.set_progress(0.0, visible=False)
        if action.startswith("Ошибка"):
            self.set_status(f"{action} — пакет {pkg.name}")
        else:
            ok = is_installed(pkg.name) if action.startswith("Установ") \
                else not is_installed(pkg.name)
            if ok:
                self.set_status(f"{action} {pkg.name} завершена")
            else:
                self.set_status(f"{action} {pkg.name}: ошибка, смотрите вывод")
        self.icons.cache.pop(pkg.name, None)
        self.load_installed()
        if self.selected_section != "Установленные":
            self.load_section(self.selected_section)
        return False

    # --------------------------------------------------------------- #
    def set_status(self, text):
        self.status_label.set_text(text)

    def set_progress(self, fraction, visible=False, text=""):
        self.progressbar.set_visible(visible)
        self.progressbar.set_fraction(fraction)
        self.progressbar.set_text(text)


# --------------------------------------------------------------------------- #
class MytishchiApp(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID)

    def do_activate(self):
        win = MytishchiWindow(self)
        win.show_all()


if __name__ == "__main__":
    MytishchiApp().run(None)
