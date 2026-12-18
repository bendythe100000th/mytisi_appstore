#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Мытищи 1.3.7 — магазин приложений для Arch Linux (GTK3).
Только официальные репозитории (pacman через polkit).
Приложения = пакеты с .desktop-файлами; категории; порционная отрисовка
списка; живой прогресс-бар через pty; защита от зависших процессов;
подробный журнал операций в /tmp/mytishchi.log.
Файлы баз проверяются по /var/lib/pacman/sync/*.files, приложения
отбираются через pacman -Fl (не через pacman -F по каталогу)."""

import fcntl
import glob
import os
import pty
import re
import select
import shutil
import struct
import subprocess
import termios
import threading
import time

import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, GLib, Pango

APP_ID = "ru.mytishchi.Store"
VERSION = "1.3.7"
PKEXEC = shutil.which("pkexec")
PACMAN = shutil.which("pacman") or "/usr/bin/pacman"

RE_PERCENT = re.compile(r"(\d+)%")
RE_BREAK = re.compile(r"[\r\n]")
DESKTOP_DIR = "/usr/share/applications"
CAT_ALL = "Все приложения"
STREAM_IDLE_TIMEOUT = 90   # сек тишины процесса, после которых он считается зависшим
MAX_SHOWN = 400            # сколько строк реально рисуем (остальное — через фильтры)
BATCH_SIZE = 50            # строк за один проход главного цикла
FALLBACK_ICON = "application-x-executable-symbolic"
LOG_PATH = "/tmp/mytishchi.log"


def log(*parts):
    """Прикладной журнал — для диагностики проблем с pacman."""
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(time.strftime("[%H:%M:%S] ")
                    + " ".join(str(p) for p in parts) + "\n")
    except OSError:
        pass


# --------------------------------------------------------------------------- #
#  Модель пакета
# --------------------------------------------------------------------------- #
class Package:
    def __init__(self, name, repo, version, description=""):
        self.name = name
        self.repo = repo          # core / extra / multilib / installed
        self.version = version
        self.description = description
        self.installed = False
        self.category = "Прочее"
        self.icon_name = None


# --------------------------------------------------------------------------- #
#  Запуск команд (LC_ALL=C — стабильный формат вывода независимо от локали)
# --------------------------------------------------------------------------- #
def run(cmd, timeout=120):
    """Быстрый синхронный запуск. Вызывать только из рабочих потоков!"""
    env = dict(os.environ, LC_ALL="C")
    try:
        p = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=timeout, env=env)
        log("run", " ".join(cmd), "-> код", p.returncode)
        return p.returncode, p.stdout + p.stderr
    except FileNotFoundError:
        log("run", " ".join(cmd), "-> файл не найден")
        return 128, ""
    except subprocess.TimeoutExpired:
        log("run", " ".join(cmd), "-> таймаут", timeout)
        return 124, ""
    except OSError as e:
        log("run", " ".join(cmd), "-> OSError", e)
        return 129, ""


def stream_run(cmd, on_output, idle_timeout=STREAM_IDLE_TIMEOUT):
    """Потоковое выполнение на псевдотерминале (pty).

    pacman прячет прогресс-бар, когда его вывод — не терминал: из-под pipe
    он молчал всю загрузку баз, и таймаут тишины убивал его посреди
    скачивания. pty заставляет pacman рисовать проценты как в терминале —
    мы их читаем, бар живёт, а таймаут срабатывает только на настоящие
    зависания. Последние строки вывода уходят в on_output третьим аргументом
    и записываются в журнал."""
    env = dict(os.environ, LC_ALL="C")
    log("stream", " ".join(cmd))
    try:
        master, slave = pty.openpty()
    except OSError:
        master = slave = None

    if master is not None:
        try:
            fcntl.ioctl(slave, termios.TIOCSWINSZ,
                        struct.pack("HHHH", 24, 100, 0, 0))
        except OSError:
            pass
        proc = subprocess.Popen(cmd, stdout=slave, stderr=slave,
                                stdin=subprocess.DEVNULL, env=env)
        os.close(slave)
        fd = master
    else:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, env=env)
        fd = proc.stdout.fileno()

    log_lines = []

    def handle(raw):
        text = raw.decode("utf-8", errors="replace")
        log_lines.append(text)
        if len(log_lines) > 400:
            del log_lines[:200]
        m = RE_PERCENT.search(text)
        if m:
            on_output(-1, int(m.group(1)))

    timed_out = False
    try:
        while True:
            ready, _, _ = select.select([fd], [], [], idle_timeout)
            if not ready:
                timed_out = True
                break
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            handle(chunk)
    finally:
        if master is not None:
            try:
                os.close(master)
            except OSError:
                pass
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except Exception:
                pass

    text = "".join(log_lines)[-4000:]
    if timed_out:
        log("stream", " ".join(cmd), "-> ТАЙМАУТ ТИШИНЫ")
        on_output(124, "", text)
    else:
        log("stream", " ".join(cmd), "-> код", proc.returncode)
        on_output(proc.returncode, "", text)


# --------------------------------------------------------------------------- #
#  pacman: данные о пакетах
# --------------------------------------------------------------------------- #
def installed_names():
    code, out = run([PACMAN, "-Qn"])
    if code != 0:
        return set()
    return {line.split()[0] for line in out.splitlines() if line.split()}


def repo_search(query):
    results = {}
    code, out = run([PACMAN, "-Ss", query])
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
    return run([PACMAN, "-Qi", name])[0] == 0


def refresh_db():
    if PKEXEC:
        return run([PKEXEC, PACMAN, "-Sy"], timeout=900)
    return 128, ""


# --------------------------------------------------------------------------- #
#  Приложения: пакеты с .desktop-файлами
# --------------------------------------------------------------------------- #
DESKTOP_CAT_MAP = {
    "Game": "Игры",
    "Network": "Интернет",
    "AudioVideo": "Мультимедиа",
    "Audio": "Мультимедиа",
    "Video": "Мультимедиа",
    "Graphics": "Графика",
    "Office": "Офис",
    "Development": "Разработка",
    "Science": "Наука и образование",
    "Education": "Наука и образование",
    "Utility": "Утилиты",
    "Settings": "Настройки",
    "System": "Система",
}

DESC_RULES = [
    ("Игры", ("game", "игр", "аркад")),
    ("Интернет", ("browser", "браузер", "mail", "почт", "irc", "chat",
                  "torrent", "ftp", "messenger", "мессенджер", "web ")),
    ("Мультимедиа", ("audio", "video", "music", "player", "медиа",
                     "аудио", "видео", "музык", "плеер")),
    ("Графика", ("graphics", "image editor", "photo", "рисов", "граф")),
    ("Офис", ("office", "word", "spreadsheet", "pdf", "офис", "текстов")),
    ("Разработка", ("ide", "programming", "development", "компилятор",
                    "разработк", "отладчик")),
    ("Наука и образование", ("science", "math", "educat", "наук",
                             "матем", "обучен")),
    ("Настройки", ("settings", "configuration", "configur", "настрой")),
    ("Система", ("system monitor", "disk", "монитор", "системн")),
    ("Утилиты", ("utility", "archive", "manager", "утилит", "архив")),
]


def desktop_info(path):
    """(категория, иконка) из desktop-файла — вызывается только в фоне."""
    cat, icon = None, None
    try:
        with open(path, encoding="utf-8", errors="ignore") as f:
            in_entry = False
            for line in f:
                line = line.strip()
                if line == "[Desktop Entry]":
                    in_entry = True
                    continue
                if line.startswith("["):
                    in_entry = False
                    continue
                if not in_entry:
                    continue
                if line.startswith("Categories=") and cat is None:
                    for c in line.split("=", 1)[1].strip().split(";"):
                        if c in DESKTOP_CAT_MAP:
                            cat = DESKTOP_CAT_MAP[c]
                            break
                elif line.startswith("Icon=") and icon is None:
                    icon = line.split("=", 1)[1].strip() or None
                if cat and icon:
                    break
    except OSError:
        pass
    return cat, icon


def guess_category(desc):
    d = (desc or "").lower()
    for cat, keys in DESC_RULES:
        if any(k in d for k in keys):
            return cat
    return "Прочее"


def files_db_ready():
    """Файлы баз (-Fy) лежат в /var/lib/pacman/sync/<репозиторий>.files.
    Проверяем их существование — без запуска pacman.

    Раньше проверка вызывала pacman -F /usr/share/applications, но
    pacman -F ищет только файлы: каталог в базе файлов не значится,
    запрос всегда возвращал «ничего не найдено» (код 1), и приложение
    считало базу недоступной, хотя -Fy её успешно скачал."""
    return len(glob.glob("/var/lib/pacman/sync/*.files")) > 0


def repo_app_names():
    """Имена пакетов репозиториев с .desktop-файлами. None — база не готова.

    Перечисляем файлы всех пакетов (pacman -Fl) и отбираем .desktop
    из нужного каталога. Пакеты, у которых в /usr/share/applications
    нет ни одного .desktop, в магазин не попадают — это библиотеки
    и консольные утилиты, а не приложения."""
    if not files_db_ready():
        return None
    code, out = run([PACMAN, "-Fl"], timeout=600)
    if code != 0:
        return None
    names = set()
    prefix = DESKTOP_DIR + "/"
    for line in out.splitlines():
        parts = line.split(None, 2)   # repo pkgname путь
        if len(parts) == 3 and parts[2].startswith(prefix) \
                and parts[2].endswith(".desktop"):
            names.add(parts[1])
    return names


def repo_app_packages():
    """Все приложения репозиториев. Второе значение — есть ли база файлов."""
    allp = {}
    code, out = run([PACMAN, "-Sl"])
    if code == 0:
        for line in out.splitlines():
            parts = line.split(None, 3)
            if len(parts) >= 3:
                desc = parts[3] if len(parts) > 3 else ""
                p = Package(parts[1], parts[0], parts[2], desc)
                p.category = guess_category(desc)
                allp[parts[1]] = p
    app_names = repo_app_names()
    if app_names is None:
        return list(allp.values()), False
    have = installed_names()
    for name, p in allp.items():
        p.installed = name in have
    return [p for n, p in allp.items() if n in app_names], True


def installed_app_packages():
    """Установленные приложения: категории и иконки — из desktop-файлов,
    одним проходом pacman -Qo, без запуска процессов на каждый пакет."""
    pkgs = {}
    code, out = run([PACMAN, "-Qn"])
    if code == 0:
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 2:
                p = Package(parts[0], "installed", parts[1])
                p.installed = True
                pkgs[parts[0]] = p
    files = sorted(glob.glob(os.path.join(DESKTOP_DIR, "*.desktop")))
    if files:
        code, out = run([PACMAN, "-Qo"] + files)
        if code == 0:
            for line in out.splitlines():
                if " is owned by " not in line:
                    continue
                path, owner = line.split(" is owned by ", 1)
                name = owner.split()[0]
                if name not in pkgs:
                    continue
                cat, icon = desktop_info(path)
                if pkgs[name].category == "Прочее" and cat:
                    pkgs[name].category = cat
                if pkgs[name].icon_name is None and icon:
                    pkgs[name].icon_name = icon
    return list(pkgs.values())


# --------------------------------------------------------------------------- #
#  Иконки: только готовые имена, никаких subprocess в главном потоке
# --------------------------------------------------------------------------- #
class IconProvider:
    def __init__(self):
        self.cache = {}
        self.theme = Gtk.IconTheme.get_default()

    def get_icon(self, pkg, size=Gtk.IconSize.DND):
        key = (pkg.name, size)
        if key in self.cache:
            return self.cache[key]
        image = Gtk.Image()
        name = pkg.icon_name
        if name:
            if os.path.isabs(name) and os.path.exists(name):
                image.set_from_file(name)
            elif self.theme.has_icon(name):
                image.set_from_icon_name(name, size)
            else:
                image.set_from_icon_name(FALLBACK_ICON, size)
        else:
            image.set_from_icon_name(FALLBACK_ICON, size)
        self.cache[key] = image
        return image


# --------------------------------------------------------------------------- #
#  Окно
# --------------------------------------------------------------------------- #
class MytishchiWindow(Gtk.ApplicationWindow):
    SECTIONS = [
        ("Установленные", "applications-system-symbolic"),
        ("Репозитории", "system-software-symbolic"),
    ]

    def __init__(self, app):
        super().__init__(application=app, title="Мытищи")
        self.set_default_size(1000, 660)
        self._op_running = False
        self._query = ""
        self._files_db_syncing = False
        self._last_op_error = ""
        self.icons = IconProvider()

        header = Gtk.HeaderBar()
        header.set_show_close_button(True)
        header.set_title("Мытищи")
        header.set_subtitle(f"Магазин приложений Arch Linux · v{VERSION}")
        self.set_titlebar(header)

        self.search_entry = Gtk.SearchEntry()
        self.search_entry.set_placeholder_text("Поиск приложений…")
        self.search_entry.connect("search-changed", self.on_search_changed)
        header.pack_start(self.search_entry)

        btn_refresh = Gtk.Button.new_from_icon_name("view-refresh-symbolic",
                                                    Gtk.IconSize.BUTTON)
        btn_refresh.set_tooltip_text("Обновить базы пакетов")
        btn_refresh.connect("clicked", self.on_refresh_db)
        header.pack_end(btn_refresh)

        btn_upgrade = Gtk.Button.new_from_icon_name("software-update-symbolic",
                                                    Gtk.IconSize.BUTTON)
        btn_upgrade.set_tooltip_text("Обновить все пакеты")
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
            self.stack.add_named(page["outer"], title)

        self.listbox.connect("row-selected", self.on_section_selected)
        sidebar.pack_start(self.listbox, False, False, 0)

        cat_label = Gtk.Label(label="Категория:", xalign=0)
        cat_label.get_style_context().add_class("dim-label")
        self.category_combo = Gtk.ComboBoxText()
        self.cat_handler = self.category_combo.connect(
            "changed", self.on_category_changed)
        sidebar.pack_start(cat_label, False, False, 0)
        sidebar.pack_start(self.category_combo, False, False, 0)

        self.status_label = Gtk.Label(label="Готово", xalign=0, wrap=True)
        self.status_label.get_style_context().add_class("dim-label")
        self.progressbar = Gtk.ProgressBar(show_text=True, text="")
        self.progressbar.set_no_show_all(True)
        self.progressbar.set_visible(False)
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
        return {"outer": outer, "list": listbox, "slot": slot,
                "details": None, "all_pkgs": [],
                "pkgs": [], "gen": 0, "batch": 0, "total": 0}

    def _fill_list(self, page, pkgs, total=None):
        """Очищает список и запускает порционную заливку строк."""
        page["gen"] += 1
        gen = page["gen"]
        for child in page["list"].get_children():
            page["list"].remove(child)
        page["pkgs"] = pkgs
        page["total"] = len(pkgs) if total is None else total
        page["batch"] = 0
        self._clear_details(page)
        GLib.idle_add(self._fill_batch, page, gen)

    def _fill_batch(self, page, gen):
        if page["gen"] != gen:
            return False   # список уже пересобрали — порция не нужна
        start = page["batch"]
        chunk = page["pkgs"][start:start + BATCH_SIZE]
        for pkg in chunk:
            page["list"].add(self._make_pkg_row(pkg))
        page["batch"] = start + len(chunk)
        page["list"].show_all()
        return page["batch"] < len(page["pkgs"])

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
        desc = Gtk.Label(label=f"[{pkg.category}] {pkg.description}".strip()
                         or "(без описания)", xalign=0)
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
    #  Фильтрация: категория + поиск
    # --------------------------------------------------------------- #
    def _refresh_view(self, section):
        page = self.views[section]
        pkgs = page.get("all_pkgs", [])
        q = self._query.lower()
        cat = self.category_combo.get_active_text()
        matched = [p for p in pkgs
                   if (not cat or cat == CAT_ALL or p.category == cat)
                   and (not q or q in p.name.lower()
                        or q in (p.description or "").lower())]
        shown = matched[:MAX_SHOWN]
        self._fill_list(page, shown, total=len(matched))

        cats = [CAT_ALL] + sorted({p.category for p in pkgs if p.category})
        current = self.category_combo.get_active_text()
        self.category_combo.handler_block(self.cat_handler)
        self.category_combo.remove_all()
        for c in cats:
            self.category_combo.append_text(c)
        if current in cats:
            self.category_combo.set_active(cats.index(current))
        else:
            self.category_combo.set_active(0)
        self.category_combo.handler_unblock(self.cat_handler)

        if len(matched) > MAX_SHOWN:
            self.set_status(f"Показано: {MAX_SHOWN} из {len(matched)} "
                            f"приложений (уточните поиск или категорию)")
        else:
            self.set_status(f"Показано: {len(matched)} из {len(pkgs)} приложений")

    def on_category_changed(self, combo):
        self._refresh_view(self.selected_section)

    # --------------------------------------------------------------- #
    #  Загрузка разделов и поиск
    # --------------------------------------------------------------- #
    def load_installed(self):
        self.set_status("Загружаю установленные…")
        threading.Thread(target=self._load_installed_thread,
                         daemon=True).start()

    def _load_installed_thread(self):
        apps = installed_app_packages()
        GLib.idle_add(self._after_load, "Установленные", apps, True)

    def load_section(self, section):
        self.set_status(f"Загружаю {section}…")
        threading.Thread(target=self._load_repo_thread, daemon=True).start()

    def _load_repo_thread(self):
        # 1. Сразу показываем список; фильтр приложений применяем, только
        #    если база файлов уже на месте. Никаких блокирующих ожиданий.
        apps, have_files = repo_app_packages()
        GLib.idle_add(self._after_load, "Репозитории", apps, have_files)

        # 2. Если базы файлов нет — качаем её в фоне, не мешая работе.
        if not have_files and PKEXEC and not self._files_db_syncing:
            self._files_db_syncing = True
            self._stage("Скачиваю базу файлов (pacman -Fy), интерфейс "
                        "работает — фильтр применится автоматически")
            stream_run([PKEXEC, PACMAN, "--color=never", "-Fy"],
                       self._stream_cb)
            self._files_db_syncing = False
            if files_db_ready():
                apps, have_files = repo_app_packages()
                GLib.idle_add(self._after_load, "Репозитории",
                              apps, have_files)
            else:
                GLib.idle_add(self._sync_failed)

    def _sync_failed(self):
        self.set_progress(0.0, visible=False)
        text = self._last_op_error or ""
        errs = [l.strip() for l in text.splitlines()
                if "error:" in l.lower() or "warning:" in l.lower()]
        if errs:
            detail = " Pacman пишет: " + " · ".join(errs)[-250:]
        elif text.strip():
            detail = " Вывод pacman: " + text.strip()[-200:]
        else:
            detail = ""
        self.set_status("Базу файлов скачать не удалось." + detail +
                        " Проверить вручную: pkexec pacman -Fy. "
                        "Подробный журнал: " + LOG_PATH)
        return False

    def _after_load(self, section, apps, have_files=True):
        if section == "Репозитории" and self._query:
            return False
        page = self.views[section]
        page["all_pkgs"] = sorted(apps, key=lambda p: p.name)
        self._refresh_view(section)
        if not have_files and not self._files_db_syncing:
            self.set_status("База файлов недоступна — показаны все пакеты. "
                            "Нажмите «Обновить базы» для pacman -Fy")
        return False

    def on_section_selected(self, listbox, row):
        if row is None:
            return
        title = self.section_names[listbox.get_children().index(row)]
        self.selected_section = title
        self.stack.set_visible_child_name(title)
        if title == "Установленные":
            self.load_installed()
        else:
            self.load_section(title)

    def on_search_changed(self, entry):
        self._query = entry.get_text().strip()
        if len(self._query) < 2:
            if not self._query:
                if self.selected_section == "Установленные":
                    self.load_installed()
                else:
                    self.load_section(self.selected_section)
            return
        threading.Thread(target=self._do_search,
                         args=(self._query,), daemon=True).start()

    def _do_search(self, query):
        repo = repo_search(query)
        app_names = repo_app_names()
        have = installed_names()
        results = []
        for name, p in repo.items():
            p.installed = name in have
            if app_names is None or name in app_names:
                p.category = guess_category(p.description)
                results.append(p)
        results = sorted(results, key=lambda p: p.name)

        def apply():
            page = self.views["Репозитории"]
            page["all_pkgs"] = results
            self.stack.set_visible_child_name("Репозитории")
            self._refresh_view("Репозитории")
            return False
        GLib.idle_add(apply)

    def on_refresh_db(self, button):
        if self._op_running or self._files_db_syncing:
            return
        self._files_db_syncing = True
        self.set_status("Обновляю базы пакетов (pacman -Sy, затем -Fy)…")
        threading.Thread(target=self._do_refresh_db, daemon=True).start()

    def _do_refresh_db(self):
        refresh_db()
        stream_run([PKEXEC, PACMAN, "--color=never", "-Fy"], self._stream_cb)
        self._files_db_syncing = False
        ok = files_db_ready()
        log("refresh_db", "итог:", "успех" if ok else "НЕУДАЧА")
        if self.selected_section == "Установленные":
            GLib.idle_add(self.load_installed)
        else:
            self._stage("Пересчитываю приложения…")
            apps, have_files = repo_app_packages()
            GLib.idle_add(self._after_load, self.selected_section,
                          apps, have_files)
        if not ok:
            GLib.idle_add(self._sync_failed)

    def on_upgrade_all(self, button):
        if self._op_running:
            return
        self._op_running = True
        self.set_status("Обновление всех пакетов…")
        threading.Thread(target=self._do_upgrade, daemon=True).start()

    def _do_upgrade(self):
        stream_run([PKEXEC, PACMAN, "--color=never", "-Syu", "--noconfirm"],
                   self._stream_cb)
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
            f"<span foreground='gray'>{pkg.repo} · {pkg.version} · "
            f"{pkg.category} · {state}</span>")
        title_box.pack_start(title, False, False, 0)
        title_box.pack_start(subtitle, False, False, 0)
        hbox.pack_start(title_box, True, True, 0)
        box.pack_start(hbox, False, False, 0)

        desc = Gtk.Label(xalign=0, wrap=True)
        desc.set_text(pkg.description or "(описание недоступно)")
        desc.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        box.pack_start(desc, False, False, 0)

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
        else:
            self.set_status(f"Установка {pkg.name}…")
            threading.Thread(target=self._install_stream, args=(pkg,),
                             daemon=True).start()

    def _install_stream(self, pkg):
        stream_run([PKEXEC, PACMAN, "--color=never", "-S", "--noconfirm",
                    pkg.name], self._stream_cb)
        GLib.idle_add(self._after_operation, pkg, "Установка")

    def _remove_stream(self, pkg):
        stream_run([PKEXEC, PACMAN, "--color=never", "-Rns", "--noconfirm",
                    pkg.name], self._stream_cb)
        GLib.idle_add(self._after_operation, pkg, "Удаление")

    def _stream_cb(self, code, payload, text=""):
        self._last_op_error = text   # сохраняем вывод для _sync_failed
        def apply():
            if code == -1:
                self.set_progress(payload / 100.0, visible=True,
                                  text=f"{payload}%")
                return False
            self.set_progress(0.0, visible=False)
            if code == 124:
                self.set_status("Операция прервана: процесс молчал слишком "
                                "долго (проверьте polkit-агент и сеть)")
            elif code != 0:
                errs = [l.strip() for l in text.splitlines()
                        if "error:" in l.lower() or "warning:" in l.lower()]
                msg = " · ".join(errs)[-300:] if errs else text.strip()[-200:]
                self.set_status(f"Ошибка pacman (код {code}): {msg}")
            return False
        GLib.idle_add(apply)

    def _after_operation(self, pkg, action):
        self._op_running = False
        self.set_progress(0.0, visible=False)
        ok = is_installed(pkg.name) if action.startswith("Установ") \
            else not is_installed(pkg.name)
        if ok:
            self.set_status(f"{action} {pkg.name} завершена")
        else:
            self.set_status(f"{action} {pkg.name}: ошибка, смотрите вывод")
        self.icons.cache.clear()
        self.load_installed()
        if self.selected_section != "Установленные":
            self.load_section(self.selected_section)
        return False

    # --------------------------------------------------------------- #
    def _stage(self, text):
        GLib.idle_add(self.set_status, text)

    def set_status(self, text):
        GLib.idle_add(self.status_label.set_text, text)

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
