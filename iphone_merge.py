from __future__ import annotations

import csv
import hashlib
import json
import os
import queue
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import tkinter as tk
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk


APP_NAME = "iPhone Merge"
MEDIA_EXTENSIONS = {".jpg", ".jpeg", ".heic", ".png", ".gif", ".mov", ".mp4", ".m4v", ".aae", ".dng"}


def safe_name(value: str) -> str:
    value = re.sub(r"[<>:\\/?*|\x00-\x1f]", "_", value.strip())
    return value[:80] or "iPhone"


def escape_vcard(value: str) -> str:
    return value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def normalize_phone(value: str) -> str:
    digits = re.sub(r"\D", "", value)
    return digits[-10:] if len(digits) >= 10 else digits


def normalize_email(value: str) -> str:
    return value.strip().lower()


def format_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


@dataclass
class Contact:
    first: str = ""
    last: str = ""
    middle: str = ""
    organization: str = ""
    phones: list[tuple[str, str]] = field(default_factory=list)
    emails: list[tuple[str, str]] = field(default_factory=list)
    source: str = ""

    @property
    def display_name(self) -> str:
        return " ".join(x for x in (self.first, self.middle, self.last) if x).strip() or self.organization or "Без имени"

    def keys(self) -> set[str]:
        result = {f"p:{normalize_phone(v)}" for _, v in self.phones if normalize_phone(v)}
        result |= {f"e:{normalize_email(v)}" for _, v in self.emails if normalize_email(v)}
        if not result:
            result.add("n:" + re.sub(r"\s+", " ", self.display_name.lower()).strip())
        return result


class ContactStore:
    def __init__(self) -> None:
        self.contacts: list[Contact] = []
        self.duplicates: list[tuple[str, str, str]] = []

    def add_many(self, new_contacts: list[Contact]) -> None:
        key_map: dict[str, Contact] = {}
        for contact in self.contacts:
            for key in contact.keys():
                key_map[key] = contact
        for incoming in new_contacts:
            match = next((key_map[k] for k in incoming.keys() if k in key_map), None)
            if match is None:
                self.contacts.append(incoming)
                for key in incoming.keys():
                    key_map[key] = incoming
                continue
            self.duplicates.append((incoming.display_name, match.display_name, incoming.source))
            existing_phones = {normalize_phone(v) for _, v in match.phones}
            existing_emails = {normalize_email(v) for _, v in match.emails}
            match.phones.extend((t, v) for t, v in incoming.phones if normalize_phone(v) not in existing_phones)
            match.emails.extend((t, v) for t, v in incoming.emails if normalize_email(v) not in existing_emails)
            if not match.organization:
                match.organization = incoming.organization

    def export(self, output: Path) -> None:
        output.mkdir(parents=True, exist_ok=True)
        with (output / "contacts.vcf").open("w", encoding="utf-8", newline="\r\n") as f:
            for c in sorted(self.contacts, key=lambda x: x.display_name.casefold()):
                f.write("BEGIN:VCARD\nVERSION:3.0\n")
                f.write(f"N:{escape_vcard(c.last)};{escape_vcard(c.first)};{escape_vcard(c.middle)};;\n")
                f.write(f"FN:{escape_vcard(c.display_name)}\n")
                if c.organization:
                    f.write(f"ORG:{escape_vcard(c.organization)}\n")
                for label, value in c.phones:
                    f.write(f"TEL;TYPE={vcard_type(label, 'CELL')}:{escape_vcard(value)}\n")
                for label, value in c.emails:
                    f.write(f"EMAIL;TYPE={vcard_type(label, 'INTERNET')}:{escape_vcard(value)}\n")
                f.write("END:VCARD\n")
        with (output / "contact_duplicates.csv").open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f, delimiter=";")
            writer.writerow(["Пропущенный дубль", "Объединён с", "Источник"])
            writer.writerows(self.duplicates)


def vcard_type(label: str, fallback: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_-]", "", label or "").upper()
    mapping = {"IPHONE": "CELL", "MOBILE": "CELL", "HOME": "HOME", "WORK": "WORK", "MAIN": "VOICE"}
    return mapping.get(clean, clean or fallback)


def find_backup_roots() -> list[Path]:
    candidates = [
        Path(os.environ.get("APPDATA", "")) / "Apple Computer" / "MobileSync" / "Backup",
        Path(os.environ.get("USERPROFILE", "")) / "Apple" / "MobileSync" / "Backup",
    ]
    return [p for p in candidates if p.exists()]


def backup_name(backup: Path) -> str:
    info = backup / "Info.plist"
    if info.exists():
        try:
            import plistlib
            with info.open("rb") as f:
                data = plistlib.load(f)
            return str(data.get("Device Name") or data.get("Display Name") or backup.name)
        except Exception:
            pass
    return backup.name


def locate_backup_file(backup: Path, relative_path: str) -> Path | None:
    manifest = backup / "Manifest.db"
    if not manifest.exists():
        return None
    con = sqlite3.connect(f"file:{manifest.as_posix()}?mode=ro", uri=True)
    try:
        row = con.execute("SELECT fileID FROM Files WHERE domain='HomeDomain' AND relativePath=? LIMIT 1", (relative_path,)).fetchone()
    finally:
        con.close()
    if not row:
        return None
    file_id = row[0]
    modern = backup / file_id[:2] / file_id
    legacy = backup / file_id
    return modern if modern.exists() else legacy if legacy.exists() else None


def table_columns(con: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in con.execute(f"PRAGMA table_info({table})")}


def extract_contacts(backup: Path) -> list[Contact]:
    db = locate_backup_file(backup, "Library/AddressBook/AddressBook.sqlitedb")
    if not db:
        raise RuntimeError("База контактов в резервной копии не найдена. Возможно, копия зашифрована или контакты не сохранены локально.")
    con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        cols = table_columns(con, "ABPerson")
        wanted = [x for x in ("First", "Last", "Middle", "Organization") if x in cols]
        people = con.execute(f"SELECT ROWID AS person_id{',' if wanted else ''}{','.join(wanted)} FROM ABPerson").fetchall()
        mv_cols = table_columns(con, "ABMultiValue")
        has_multi = {"record_id", "property", "value"}.issubset(mv_cols)
        result = []
        source = backup_name(backup)
        for p in people:
            c = Contact(
                first=(p["First"] or "") if "First" in p.keys() else "",
                last=(p["Last"] or "") if "Last" in p.keys() else "",
                middle=(p["Middle"] or "") if "Middle" in p.keys() else "",
                organization=(p["Organization"] or "") if "Organization" in p.keys() else "",
                source=source,
            )
            if has_multi:
                tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "ABMultiValueLabel" in tables:
                    rows = con.execute(
                        "SELECT m.property, COALESCE(l.value, CAST(m.label AS TEXT), '') AS label, m.value "
                        "FROM ABMultiValue m LEFT JOIN ABMultiValueLabel l ON l.ROWID=m.label WHERE m.record_id=?",
                        (p["person_id"],),
                    ).fetchall()
                else:
                    rows = con.execute("SELECT property, CAST(label AS TEXT) AS label, value FROM ABMultiValue WHERE record_id=?", (p["person_id"],)).fetchall()
                for row in rows:
                    label = clean_apple_label(row["label"] or "")
                    if row["property"] == 3 and row["value"]:
                        c.phones.append((label, str(row["value"])))
                    elif row["property"] == 4 and row["value"]:
                        c.emails.append((label, str(row["value"])))
            if c.display_name != "Без имени" or c.phones or c.emails:
                result.append(c)
        return result
    finally:
        con.close()


def unescape_vcard(value: str) -> str:
    return value.replace("\\n", "\n").replace("\\N", "\n").replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\")


def extract_vcard_contacts(path: Path) -> list[Contact]:
    raw = path.read_text(encoding="utf-8-sig", errors="replace")
    unfolded = re.sub(r"\r?\n[ \t]", "", raw)
    cards = re.findall(r"BEGIN:VCARD(.*?)END:VCARD", unfolded, flags=re.I | re.S)
    contacts: list[Contact] = []
    for block in cards:
        c = Contact(source=path.name)
        fn = ""
        for line in block.splitlines():
            if ":" not in line:
                continue
            head, value = line.split(":", 1)
            name = head.split(";", 1)[0].upper()
            value = unescape_vcard(value.strip())
            if name == "N":
                parts = value.split(";") + ["", "", ""]
                c.last, c.first, c.middle = parts[0], parts[1], parts[2]
            elif name == "FN":
                fn = value
            elif name == "ORG":
                c.organization = value.split(";", 1)[0]
            elif name == "TEL":
                label_match = re.search(r"TYPE=([^;:,]+)", head, flags=re.I)
                c.phones.append((label_match.group(1) if label_match else "CELL", value))
            elif name == "EMAIL":
                label_match = re.search(r"TYPE=([^;:,]+)", head, flags=re.I)
                c.emails.append((label_match.group(1) if label_match else "INTERNET", value))
        if not any((c.first, c.last, c.middle)) and fn:
            c.first = fn
        if c.display_name != "Без имени" or c.phones or c.emails:
            contacts.append(c)
    if not contacts:
        raise RuntimeError(f"В файле {path.name} не найдено контактов.")
    return contacts


def clean_apple_label(label: str) -> str:
    label = str(label).replace("_$!<", "").replace(">!$_", "")
    return label or "OTHER"


POWERSHELL_MEDIA_SCRIPT = r'''
param([string]$Destination, [string]$PhoneName, [int]$WorkerIndex = 0, [int]$WorkerCount = 1, [switch]$ProbeOnly)
$ErrorActionPreference = 'Stop'
$OutputEncoding = [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
function Emit-Line([string]$Value) {
  [Console]::Out.WriteLine($Value)
  [Console]::Out.Flush()
}
if ($WorkerCount -gt 1 -and $WorkerIndex -gt 0) {
  Start-Sleep -Seconds ($WorkerIndex * 4)
}
$shell = New-Object -ComObject Shell.Application
$computer = $shell.Namespace(17)
$phone = @($computer.Items()) | Where-Object { $_.Name -match 'iPhone' } | Select-Object -First 1
if (-not $phone) { throw 'ERR_NO_PHONE' }
$deviceName = if ($PhoneName) { $PhoneName } else { $phone.Name }
$destPath = Join-Path $Destination $deviceName
New-Item -ItemType Directory -Force -Path $destPath | Out-Null
$dest = $shell.Namespace($destPath)
$storage = @($phone.GetFolder.Items()) | Where-Object { $_.IsFolder } | Select-Object -First 1
if (-not $storage) { throw 'ERR_NO_STORAGE' }
$dcim = @($storage.GetFolder.Items()) | Where-Object { $_.Name -eq 'DCIM' } | Select-Object -First 1
$mediaRoot = if ($dcim) { $dcim } else { $storage }
$allMediaFolders = @($mediaRoot.GetFolder.Items()) | Where-Object { $_.IsFolder } | Sort-Object Name
if (-not $allMediaFolders -or $allMediaFolders.Count -eq 0) { throw 'ERR_NO_MEDIA_FOLDERS' }
$mediaFolders = @()
for ($i = 0; $i -lt $allMediaFolders.Count; $i++) {
  if (($i % $WorkerCount) -eq $WorkerIndex) { $mediaFolders += $allMediaFolders[$i] }
}
$sourceTotal = 0
foreach ($folder in $mediaFolders) {
  $sourceTotal += @($folder.GetFolder.Items() | Where-Object { -not $_.IsFolder }).Count
}
Emit-Line "TOTAL|$WorkerIndex|$sourceTotal"
if ($ProbeOnly) { exit 0 }
function Get-WorkerFileCount {
  $result = 0
  foreach ($folder in $mediaFolders) {
    $localFolder = Join-Path $destPath $folder.Name
    if (Test-Path -LiteralPath $localFolder) {
      $result += @(Get-ChildItem -LiteralPath $localFolder -Recurse -File -ErrorAction SilentlyContinue).Count
    }
  }
  return $result
}
$before = Get-WorkerFileCount
$timer = [Diagnostics.Stopwatch]::StartNew()
$copyFlags = 1556
foreach ($folder in $mediaFolders) {
  $localFolderPath = Join-Path $destPath $folder.Name
  New-Item -ItemType Directory -Force -Path $localFolderPath | Out-Null
  $localFolder = $shell.Namespace($localFolderPath)
  $sourceItems = $folder.GetFolder.Items()
  if ($sourceItems.Count -gt 0) {
    $localFolder.CopyHere($sourceItems, $copyFlags)
  }
}
if ($sourceTotal -eq 0) {
  Emit-Line ("RESULT|" + (ConvertTo-Json @{ Worker=$WorkerIndex; Phone=$phone.Name; Folder=$destPath; Copied=0; Total=0; ElapsedSeconds=0 } -Compress))
  exit 0
}
$stable = 0; $last = -1
while ($stable -lt 20) {
  Start-Sleep -Seconds 1
  $count = Get-WorkerFileCount
  $copied = [Math]::Max(0, $count - $before)
  Emit-Line "PROGRESS|$WorkerIndex|$copied|$sourceTotal|$([int]$timer.Elapsed.TotalSeconds)"
  if ($count -eq $last) { $stable++ } else { $stable = 0; $last = $count }
}
$timer.Stop()
$after = Get-WorkerFileCount
Emit-Line ("RESULT|" + (ConvertTo-Json @{ Worker=$WorkerIndex; Phone=$phone.Name; Folder=$destPath; Copied=($after-$before); Total=$after; ElapsedSeconds=[int]$timer.Elapsed.TotalSeconds } -Compress))
'''


class MergeApp(tk.Tk):
    BLUE = "#2563EB"
    NAVY = "#0F172A"
    TEXT = "#1E293B"
    MUTED = "#64748B"
    BG = "#F1F5F9"
    WHITE = "#FFFFFF"
    GREEN = "#16A34A"

    def __init__(self) -> None:
        super().__init__()
        self.title("iPhone Merge — простой перенос данных")
        self.geometry("1000x760")
        self.minsize(880, 680)
        self.configure(bg=self.BG)
        self.output = tk.StringVar(value=str(Path.home() / "Pictures" / "iPhone Merge"))
        self.phone_label = tk.StringVar(value="iPhone 1")
        self.status = tk.StringVar(value="Готово к работе")
        self.media_progress_text = tk.StringVar(value="Ожидает запуска")
        self.device_status_text = tk.StringVar(value="Проверяю подключение iPhone…")
        self.contact_count_text = tk.StringVar(value="Добавлено телефонов: 0")
        self.contact_progress_text = tk.StringVar(value="Добавьте файлы контактов с каждого телефона")
        self.contact_result_text = tk.StringVar(value="")
        self.contact_store = ContactStore()
        self.contact_sources: list[tuple[str, Path]] = []
        self._build_styles()
        self._build()
        self._device_check_running = False
        self.after(500, self.poll_device)

    def _build_styles(self) -> None:
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("TFrame", background=self.BG)
        style.configure("Card.TFrame", background=self.WHITE)
        style.configure("TLabel", background=self.BG, foreground=self.TEXT, font=("Segoe UI", 10))
        style.configure("Card.TLabel", background=self.WHITE, foreground=self.TEXT, font=("Segoe UI", 10))
        style.configure("CardTitle.TLabel", background=self.WHITE, foreground=self.NAVY, font=("Segoe UI", 15, "bold"))
        style.configure("Muted.TLabel", background=self.WHITE, foreground=self.MUTED, font=("Segoe UI", 9))
        style.configure("Primary.TButton", background=self.BLUE, foreground="white", font=("Segoe UI", 10, "bold"), padding=(18, 10), borderwidth=0)
        style.map("Primary.TButton", background=[("active", "#1D4ED8"), ("disabled", "#94A3B8")])
        style.configure("Secondary.TButton", background="#E2E8F0", foreground=self.TEXT, font=("Segoe UI", 10), padding=(14, 9), borderwidth=0)
        style.map("Secondary.TButton", background=[("active", "#CBD5E1")])
        style.configure("TNotebook", background=self.BG, borderwidth=0)
        style.configure("TNotebook.Tab", font=("Segoe UI", 10, "bold"), padding=(18, 11), background="#E2E8F0", foreground=self.MUTED)
        style.map("TNotebook.Tab", background=[("selected", self.WHITE)], foreground=[("selected", self.BLUE)])
        style.configure("Horizontal.TProgressbar", troughcolor="#E2E8F0", background=self.BLUE, borderwidth=0)
        style.configure("Media.Horizontal.TProgressbar", troughcolor="#DBEAFE", background=self.BLUE, borderwidth=0, thickness=18)
        style.configure("Contacts.Horizontal.TProgressbar", troughcolor="#DCFCE7", background=self.GREEN, borderwidth=0, thickness=14)

    def _build(self) -> None:
        header = tk.Frame(self, bg=self.NAVY, height=100)
        header.pack(fill="x")
        header.pack_propagate(False)
        tk.Label(header, text="iPhone Merge", bg=self.NAVY, fg="white", font=("Segoe UI", 22, "bold")).pack(anchor="w", padx=28, pady=(18, 0))
        tk.Label(header, text="Переносите данные по шагам — старые телефоны останутся без изменений", bg=self.NAVY, fg="#CBD5E1", font=("Segoe UI", 10)).pack(anchor="w", padx=28, pady=(2, 0))

        body = ttk.Frame(self, padding=(24, 18, 24, 12))
        body.pack(fill="both", expand=True)

        archive = ttk.Frame(body, style="Card.TFrame", padding=14)
        archive.pack(fill="x", pady=(0, 14))
        ttk.Label(archive, text="Куда сохранять данные", style="Card.TLabel", font=("Segoe UI", 10, "bold")).pack(side="left", padx=(0, 12))
        ttk.Entry(archive, textvariable=self.output, font=("Segoe UI", 10)).pack(side="left", fill="x", expand=True, ipady=5)
        ttk.Button(archive, text="Выбрать папку", style="Secondary.TButton", command=self.choose_output).pack(side="left", padx=(10, 0))

        self.tabs = ttk.Notebook(body)
        self.tabs.pack(fill="both", expand=True)
        self.media_tab = ttk.Frame(self.tabs, style="Card.TFrame", padding=24)
        self.contacts_tab = ttk.Frame(self.tabs, style="Card.TFrame", padding=24)
        self.finish_tab = ttk.Frame(self.tabs, style="Card.TFrame", padding=24)
        self.tabs.add(self.media_tab, text="1   Фото и видео")
        self.tabs.add(self.contacts_tab, text="2   Контакты")
        self.tabs.add(self.finish_tab, text="3   Новый iPhone")
        self._build_media_tab()
        self._build_contacts_tab()
        self._build_finish_tab()

        footer = ttk.Frame(body, padding=(0, 12, 0, 0))
        footer.pack(fill="x")
        self.status_dot = tk.Label(footer, text="●", bg=self.BG, fg=self.GREEN, font=("Segoe UI", 12))
        self.status_dot.pack(side="left")
        ttk.Label(footer, textvariable=self.status).pack(side="left", padx=(6, 0))
        ttk.Button(footer, text="Открыть общий архив", style="Secondary.TButton", command=self.open_output).pack(side="right")
        self.progress = ttk.Progressbar(body, mode="indeterminate")
        self.progress.pack(fill="x", pady=(8, 0))

    def _build_media_tab(self) -> None:
        ttk.Label(self.media_tab, text="Скопируйте фото и видео", style="CardTitle.TLabel").pack(anchor="w")
        ttk.Label(self.media_tab, text="Подключайте по одному разблокированному iPhone. Для каждого задайте отдельное имя.", style="Muted.TLabel").pack(anchor="w", pady=(4, 18))

        device_card = tk.Frame(self.media_tab, bg="#FFF7ED", padx=14, pady=12)
        device_card.pack(fill="x", pady=(0, 16))
        self.device_dot = tk.Label(device_card, text="●", bg="#FFF7ED", fg="#F59E0B", font=("Segoe UI", 17))
        self.device_dot.pack(side="left")
        tk.Label(device_card, textvariable=self.device_status_text, bg="#FFF7ED", fg=self.NAVY, font=("Segoe UI", 11, "bold")).pack(side="left", padx=(10, 0))

        checklist = ttk.Frame(self.media_tab, style="Card.TFrame")
        checklist.pack(fill="x")
        for text_value in ("① Подключите iPhone кабелем", "② Разблокируйте и нажмите «Доверять»", "③ Оставьте экран включённым"):
            ttk.Label(checklist, text=text_value, style="Card.TLabel", font=("Segoe UI", 10, "bold")).pack(side="left", expand=True, anchor="w")

        form = ttk.Frame(self.media_tab, style="Card.TFrame")
        form.pack(fill="x", pady=(28, 10))
        ttk.Label(form, text="Как назвать этот телефон?", style="Card.TLabel", font=("Segoe UI", 10, "bold")).grid(row=0, column=0, sticky="w")
        ttk.Label(form, text="Например: iPhone Мама или iPhone 2", style="Muted.TLabel").grid(row=1, column=0, sticky="w", pady=(2, 8))
        ttk.Entry(form, textvariable=self.phone_label, font=("Segoe UI", 12), width=34).grid(row=2, column=0, sticky="ew", ipady=7)
        form.columnconfigure(0, weight=1)

        action = ttk.Frame(self.media_tab, style="Card.TFrame")
        action.pack(fill="x", pady=(16, 0))
        self.copy_button = ttk.Button(action, text="Начать копирование фото и видео", style="Primary.TButton", command=self.copy_media)
        self.copy_button.pack(side="left")
        ttk.Label(action, text="Можно безопасно повторить — существующие файлы останутся на месте", style="Muted.TLabel").pack(side="left", padx=14)

        fast_row = ttk.Frame(self.media_tab, style="Card.TFrame")
        fast_row.pack(fill="x", pady=(14, 0))
        ttk.Label(fast_row, text="Безопасный режим", style="Card.TLabel", font=("Segoe UI", 9, "bold"), foreground=self.GREEN).pack(side="left")
        ttk.Label(fast_row, text="Один поток — iPhone не допускает параллельный доступ к медиатеке", style="Muted.TLabel").pack(side="left", padx=12)

        progress_card = tk.Frame(self.media_tab, bg="#EFF6FF", padx=16, pady=13)
        progress_card.pack(fill="x", pady=(22, 0))
        tk.Label(progress_card, text="Ход копирования", bg="#EFF6FF", fg=self.NAVY, font=("Segoe UI", 10, "bold")).pack(anchor="w")
        self.media_progress = ttk.Progressbar(progress_card, style="Media.Horizontal.TProgressbar", mode="determinate", maximum=100)
        self.media_progress.pack(fill="x", pady=(8, 6))
        tk.Label(progress_card, textvariable=self.media_progress_text, bg="#EFF6FF", fg=self.BLUE, font=("Segoe UI", 10, "bold")).pack(anchor="w")

    def _build_contacts_tab(self) -> None:
        ttk.Label(self.contacts_tab, text="Соберите контакты в один файл", style="CardTitle.TLabel").pack(anchor="w")
        ttk.Label(self.contacts_tab, text="Один телефон = один файл .vcf. Добавьте все файлы, затем нажмите одну кнопку объединения.", style="Muted.TLabel").pack(anchor="w", pady=(4, 12))

        guide = tk.Frame(self.contacts_tab, bg="#F8FAFC", padx=12, pady=10)
        guide.pack(fill="x", pady=(0, 12))
        tk.Label(guide, text="1  Экспортируйте контакты на каждом iPhone", bg="#F8FAFC", fg=self.TEXT, font=("Segoe UI", 9, "bold")).pack(side="left", expand=True, anchor="w")
        tk.Label(guide, text="2  Добавьте 4 файла .vcf", bg="#F8FAFC", fg=self.TEXT, font=("Segoe UI", 9, "bold")).pack(side="left", expand=True, anchor="w")
        tk.Label(guide, text="3  Нажмите «Объединить»", bg="#F8FAFC", fg=self.TEXT, font=("Segoe UI", 9, "bold")).pack(side="left", expand=True, anchor="w")

        toolbar = ttk.Frame(self.contacts_tab, style="Card.TFrame")
        toolbar.pack(fill="x")
        self.add_vcf_button = ttk.Button(toolbar, text="Добавить файлы .vcf", style="Primary.TButton", command=self.add_vcf_files)
        self.add_vcf_button.pack(side="left")
        tk.Label(toolbar, textvariable=self.contact_count_text, bg=self.WHITE, fg=self.BLUE, font=("Segoe UI", 11, "bold")).pack(side="left", padx=14)
        ttk.Button(toolbar, text="Найти копии Apple Devices", style="Secondary.TButton", command=self.refresh_backups).pack(side="left", padx=8)
        ttk.Button(toolbar, text="Убрать выбранное", style="Secondary.TButton", command=self.remove_contact_sources).pack(side="right")

        list_frame = tk.Frame(self.contacts_tab, bg="#E2E8F0", padx=1, pady=1)
        list_frame.pack(fill="both", expand=True, pady=12)
        self.source_list = tk.Listbox(list_frame, selectmode="extended", borderwidth=0, highlightthickness=0, font=("Segoe UI", 10), bg="white", fg=self.TEXT, selectbackground="#DBEAFE", selectforeground=self.NAVY, activestyle="none")
        self.source_list.pack(fill="both", expand=True, padx=1, pady=1)
        self.source_list.insert("end", "Пока ничего не добавлено")

        merge_bar = ttk.Frame(self.contacts_tab, style="Card.TFrame")
        merge_bar.pack(fill="x")
        self.merge_button = ttk.Button(merge_bar, text="Объединить контакты", style="Primary.TButton", command=self.merge_contacts)
        self.merge_button.pack(side="left")
        ttk.Label(merge_bar, text="Одинаковые номера и email будут объединены", style="Muted.TLabel").pack(side="left", padx=14)

        contact_progress_card = tk.Frame(self.contacts_tab, bg="#F0FDF4", padx=14, pady=10)
        contact_progress_card.pack(fill="x", pady=(12, 0))
        self.contacts_progress = ttk.Progressbar(contact_progress_card, style="Contacts.Horizontal.TProgressbar", mode="determinate", maximum=100)
        self.contacts_progress.pack(fill="x")
        tk.Label(contact_progress_card, textvariable=self.contact_progress_text, bg="#F0FDF4", fg="#166534", font=("Segoe UI", 9, "bold")).pack(anchor="w", pady=(6, 0))
        tk.Label(contact_progress_card, textvariable=self.contact_result_text, bg="#F0FDF4", fg=self.NAVY, font=("Segoe UI", 10, "bold")).pack(anchor="w", pady=(3, 0))

    def _build_finish_tab(self) -> None:
        ttk.Label(self.finish_tab, text="Перенесите результат на новый iPhone", style="CardTitle.TLabel").pack(anchor="w")
        ttk.Label(self.finish_tab, text="Когда все телефоны обработаны, выполните два последних действия.", style="Muted.TLabel").pack(anchor="w", pady=(4, 20))
        steps = [
            ("ФОТО И ВИДЕО", "Подключите новый iPhone → Apple Devices → Фото → выберите папку Media → включите видео → Применить."),
            ("КОНТАКТЫ", "Откройте Contacts\\contacts.vcf на новом iPhone и нажмите «Добавить все контакты»."),
            ("ПРОВЕРКА", "Откройте несколько фото, видео и контактов. Не удаляйте старые данные до полной проверки."),
        ]
        for number, (title, description) in enumerate(steps, 1):
            row = ttk.Frame(self.finish_tab, style="Card.TFrame")
            row.pack(fill="x", pady=8)
            tk.Label(row, text=str(number), bg=self.BLUE, fg="white", font=("Segoe UI", 12, "bold"), width=3, height=1).pack(side="left", padx=(0, 14))
            text_frame = ttk.Frame(row, style="Card.TFrame")
            text_frame.pack(side="left", fill="x", expand=True)
            ttk.Label(text_frame, text=title, style="Card.TLabel", font=("Segoe UI", 10, "bold")).pack(anchor="w")
            ttk.Label(text_frame, text=description, style="Muted.TLabel", wraplength=720).pack(anchor="w", pady=(2, 0))
        ttk.Button(self.finish_tab, text="Открыть папку с готовыми файлами", style="Primary.TButton", command=self.open_output).pack(anchor="w", pady=(22, 0))

    def poll_device(self) -> None:
        if self._device_check_running:
            self.after(3000, self.poll_device)
            return
        self._device_check_running = True

        def check() -> None:
            script = (
                "$s=New-Object -ComObject Shell.Application;"
                "$p=@($s.Namespace(17).Items())|Where-Object {$_.Name -match 'iPhone'}|Select-Object -First 1;"
                "if(-not $p){'ABSENT'}elseif(@($p.GetFolder.Items()|Where-Object {$_.IsFolder}).Count -gt 0){'READY|'+$p.Name}else{'LOCKED|'+$p.Name}"
            )
            try:
                result = subprocess.run(
                    ["powershell.exe", "-NoProfile", "-Command", script], capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=8, creationflags=subprocess.CREATE_NO_WINDOW,
                ).stdout.strip()
            except Exception:
                result = "ABSENT"

            def update() -> None:
                self._device_check_running = False
                if result.startswith("READY"):
                    name = result.split("|", 1)[1] if "|" in result else "iPhone"
                    self.device_status_text.set(f"✓ {name} подключён, разблокирован и готов")
                    self.device_dot.configure(fg=self.GREEN, bg="#F0FDF4")
                    self.device_dot.master.configure(bg="#F0FDF4")
                    for child in self.device_dot.master.winfo_children():
                        child.configure(bg="#F0FDF4")
                elif result.startswith("LOCKED"):
                    self.device_status_text.set("iPhone найден — разблокируйте экран и нажмите «Доверять»")
                    self.device_dot.configure(fg="#F59E0B", bg="#FFF7ED")
                    self.device_dot.master.configure(bg="#FFF7ED")
                    for child in self.device_dot.master.winfo_children():
                        child.configure(bg="#FFF7ED")
                else:
                    self.device_status_text.set("iPhone не найден — подключите телефон кабелем")
                    self.device_dot.configure(fg="#DC2626", bg="#FEF2F2")
                    self.device_dot.master.configure(bg="#FEF2F2")
                    for child in self.device_dot.master.winfo_children():
                        child.configure(bg="#FEF2F2")
                self.after(3000, self.poll_device)

            self.after(0, update)

        threading.Thread(target=check, daemon=True).start()

    def choose_output(self) -> None:
        selected = filedialog.askdirectory(initialdir=self.output.get())
        if selected:
            self.output.set(selected)

    def open_output(self) -> None:
        path = Path(self.output.get())
        path.mkdir(parents=True, exist_ok=True)
        os.startfile(path)

    def set_busy(self, busy: bool, text: str = "") -> None:
        state = "disabled" if busy else "normal"
        self.copy_button.configure(state=state)
        self.add_vcf_button.configure(state=state)
        self.merge_button.configure(state=state)
        if busy:
            self.progress.start(10)
            self.status_dot.configure(fg="#F59E0B")
        else:
            self.progress.stop()
            self.status_dot.configure(fg=self.GREEN)
        if text:
            self.status.set(text)

    def run_job(self, job, success, busy_text="Выполняется операция…") -> None:
        def worker():
            try:
                result = job()
                self.after(0, lambda: success(result))
            except Exception as exc:
                error_text = str(exc)
                self.after(0, lambda msg=error_text: (self.set_busy(False, "Ошибка"), messagebox.showerror(APP_NAME, msg)))
        self.set_busy(True, busy_text)
        threading.Thread(target=worker, daemon=True).start()

    def copy_media(self) -> None:
        destination = Path(self.output.get()) / "Media"
        label = safe_name(self.phone_label.get())
        self.media_progress.configure(value=0)
        self.media_progress_text.set("Подготовка списка файлов…")
        destination.mkdir(parents=True, exist_ok=True)
        script = Path(os.environ.get("TEMP", str(destination))) / "iphone_merge_copy.ps1"
        script.write_text(POWERSHELL_MEDIA_SCRIPT, encoding="utf-8-sig")
        worker_count = 1
        def job():
            events: queue.Queue = queue.Queue()
            processes = []
            output_lines: list[str] = []

            def read_process(index: int, proc: subprocess.Popen) -> None:
                assert proc.stdout is not None
                for raw_line in proc.stdout:
                    events.put(("line", index, raw_line.strip()))
                events.put(("done", index, proc.wait()))

            for index in range(worker_count):
                proc = subprocess.Popen([
                    "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script),
                    "-Destination", str(destination), "-PhoneName", label,
                    "-WorkerIndex", str(index), "-WorkerCount", str(worker_count),
                ], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                    creationflags=subprocess.CREATE_NO_WINDOW, bufsize=1)
                processes.append(proc)
                threading.Thread(target=read_process, args=(index, proc), daemon=True).start()

            progress_by_worker = {index: (0, 0, 0) for index in range(worker_count)}
            started_workers: set[int] = set()
            results = []
            failed_codes = []
            active = worker_count
            while active:
                event_type, index, payload = events.get()
                if event_type == "done":
                    active -= 1
                    if payload:
                        failed_codes.append(payload)
                    continue
                line = payload
                output_lines.append(line)
                if line.startswith("TOTAL|"):
                    try:
                        _, worker_text, total_text = line.split("|", 2)
                        worker = int(worker_text)
                        progress_by_worker[worker] = (0, int(total_text), 0)
                        started_workers.add(worker)
                        started_text = f"Подключено процессов: {len(started_workers)} из {worker_count} • найдено объектов: {sum(value[1] for value in progress_by_worker.values())}"
                        self.after(0, lambda value=started_text: self.media_progress_text.set(value))
                    except (ValueError, TypeError):
                        pass
                elif line.startswith("PROGRESS|"):
                    try:
                        _, worker_text, copied_text, total_text, elapsed_text = line.split("|", 4)
                        worker = int(worker_text)
                        progress_by_worker[worker] = (int(copied_text), int(total_text), int(elapsed_text))
                        copied = sum(value[0] for value in progress_by_worker.values())
                        total = sum(value[1] for value in progress_by_worker.values())
                        elapsed = max(value[2] for value in progress_by_worker.values())
                        remaining = int((elapsed / copied) * max(0, total - copied)) if copied else 0
                        process_label = "один процесс" if worker_count == 1 else f"{worker_count} процесса"
                        status = f"{process_label} • скопировано {copied} из {total} • прошло {format_duration(elapsed)}"
                        if copied:
                            status += f" • осталось примерно {format_duration(remaining)}"
                        percent = min(100, round((copied / total) * 100)) if total else 0
                        progress_text = f"{percent}%  •  {status}"
                        self.after(0, lambda value=status, pct=percent, detail=progress_text: (self.status.set(value), self.media_progress.configure(value=pct), self.media_progress_text.set(detail)))
                    except (ValueError, TypeError):
                        pass
                elif line.startswith("RESULT|"):
                    try:
                        results.append(json.loads(line.split("|", 1)[1]))
                    except json.JSONDecodeError:
                        pass

            if failed_codes:
                raw_error = "\n".join(output_lines)
                messages = {
                    "ERR_NO_PHONE": "iPhone не найден. Подключите и разблокируйте телефон, затем подтвердите доверие компьютеру.",
                    "ERR_NO_STORAGE": "Хранилище iPhone недоступно. Оставьте телефон разблокированным и переподключите кабель.",
                    "ERR_NO_MEDIA_FOLDERS": "Windows не видит папки с фото и видео. Разблокируйте iPhone и разрешите доступ к фото.",
                }
                friendly = next((text for code, text in messages.items() if code in raw_error), None)
                raise RuntimeError(friendly or "Не удалось скопировать фото и видео. Переподключите разблокированный iPhone и повторите попытку.")
            return {
                "Copied": sum(int(item.get("Copied", 0)) for item in results),
                "Folder": str(destination / label),
                "ElapsedSeconds": max((int(item.get("ElapsedSeconds", 0)) for item in results), default=0),
                "Workers": worker_count,
            }
        def done(result):
            elapsed = format_duration(result.get("ElapsedSeconds", 0))
            self.media_progress.configure(value=100)
            self.media_progress_text.set(f"100%  •  завершено за {elapsed}  •  новых файлов: {result.get('Copied', 0)}")
            self.set_busy(False, f"Готово: добавлено файлов — {result.get('Copied', 0)} • время {elapsed}")
            messagebox.showinfo(APP_NAME, f"Копирование завершено.\n\nПапка: {result.get('Folder')}\nНовых файлов: {result.get('Copied', 0)}\nВремя копирования: {elapsed}")
        self.run_job(job, done, "Подготовка… Не отключайте и не блокируйте iPhone")

    def refresh_backups(self) -> None:
        found: list[Path] = []
        for root in find_backup_roots():
            found.extend(p for p in root.iterdir() if p.is_dir() and (p / "Manifest.db").exists())
        added = 0
        for path in sorted(set(found), key=lambda p: p.stat().st_mtime, reverse=True):
            item = ("backup", path)
            if item not in self.contact_sources:
                self.contact_sources.append(item)
                added += 1
        self.refresh_source_list()
        if added:
            self.status.set(f"Добавлено резервных копий: {added}")
        else:
            messagebox.showinfo(APP_NAME, "Завершённых незашифрованных резервных копий пока не найдено.\n\nПроще добавить файлы .vcf кнопкой слева.")

    def add_vcf_files(self) -> None:
        selected = filedialog.askopenfilenames(title="Выберите файлы контактов", filetypes=[("Контакты vCard", "*.vcf"), ("Все файлы", "*.*")])
        for value in selected:
            item = ("vcf", Path(value))
            if item not in self.contact_sources:
                self.contact_sources.append(item)
        self.refresh_source_list()
        if selected:
            self.status.set(f"Добавлено файлов контактов: {len(selected)}")

    def refresh_source_list(self) -> None:
        self.source_list.delete(0, "end")
        if not self.contact_sources:
            self.source_list.insert("end", "Пока ничего не добавлено")
            self.contact_count_text.set("Добавлено телефонов: 0")
            self.merge_button.configure(text="Объединить контакты")
            self.contacts_progress.configure(value=0)
            self.contact_progress_text.set("Добавьте файлы контактов с каждого телефона")
            self.contact_result_text.set("")
            return
        for kind, path in self.contact_sources:
            if kind == "vcf":
                self.source_list.insert("end", f"  Файл контактов   •   {path.name}")
            else:
                stamp = datetime.fromtimestamp(path.stat().st_mtime).strftime("%d.%m.%Y %H:%M")
                self.source_list.insert("end", f"  Копия iPhone   •   {backup_name(path)}   •   {stamp}")
        count = len(self.contact_sources)
        self.contact_count_text.set(f"Добавлено телефонов: {count}")
        self.merge_button.configure(text=f"Объединить контакты — {count} файла")
        self.contact_progress_text.set("Все файлы добавлены? Нажмите кнопку объединения")

    def remove_contact_sources(self) -> None:
        indices = list(self.source_list.curselection())
        for index in reversed(indices):
            if index < len(self.contact_sources):
                del self.contact_sources[index]
        self.refresh_source_list()

    def merge_contacts(self) -> None:
        selected = list(self.contact_sources)
        if not selected:
            messagebox.showwarning(APP_NAME, "Сначала добавьте хотя бы один файл контактов .vcf или резервную копию.")
            return
        def job():
            store = ContactStore()
            counts = []
            total_sources = len(selected)
            for index, (kind, path) in enumerate(selected, 1):
                contacts = extract_vcard_contacts(path) if kind == "vcf" else extract_contacts(path)
                counts.append((path.name if kind == "vcf" else backup_name(path), len(contacts)))
                store.add_many(contacts)
                percent = round((index / total_sources) * 90)
                detail = f"Обработано файлов: {index} из {total_sources}"
                self.after(0, lambda pct=percent, value=detail: (self.contacts_progress.configure(value=pct), self.contact_progress_text.set(value)))
            out = Path(self.output.get()) / "Contacts"
            store.export(out)
            return store, counts, out
        def done(result):
            store, counts, out = result
            self.contact_store = store
            self.contacts_progress.configure(value=100)
            self.contact_progress_text.set("100% — объединение завершено")
            self.contact_result_text.set(f"Готово: {len(store.contacts)} контактов • объединено дублей: {len(store.duplicates)}")
            self.set_busy(False, f"Контактов после объединения: {len(store.contacts)}; дублей: {len(store.duplicates)}")
            details = "\n".join(f"{name}: {count}" for name, count in counts)
            messagebox.showinfo(APP_NAME, f"Контакты объединены.\n\n{details}\n\nИтого: {len(store.contacts)}\nДублей объединено: {len(store.duplicates)}\n\nФайл: {out / 'contacts.vcf'}")
            self.tabs.select(self.finish_tab)
        self.run_job(job, done, "Объединяю контакты и проверяю дубли…")


if __name__ == "__main__":
    MergeApp().mainloop()
