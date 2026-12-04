"""iPhone アプリ別バックアップツール（Windows / Mac 用）

できること
  1. USB でつないだ iPhone を PC にバックアップする（Finder/iTunes と同じ形式）
  2. バックアップの中身をアプリ（Bundle ID）ごとに一覧表示する
  3. 選んだアプリのデータだけをフォルダに書き出す
  4. 1 の後に指定アプリ以外のデータを消し、選んだアプリだけのバックアップにする
     （iPhone からは全データが送られるので、時間は変わらず容量だけ節約）

できないこと
  - アプリ単位で iPhone に「戻す」こと。iOS の仕組み上、戻すときは
    バックアップ全体の復元しかできません（このツールでも同じ）。
"""

from __future__ import annotations

import os
import queue
import shutil
import sqlite3
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path

APP_PREFIXES = ("AppDomain-", "AppDomainGroup-", "AppDomainPlugin-")
FLAG_FILE = 1


# ---------------------------------------------------------------- 中身の処理


@dataclass
class AppEntry:
    domain: str
    files: int = 0
    size: int = 0

    @property
    def kind(self) -> str:
        if self.domain.startswith("AppDomainGroup-"):
            return "共有グループ"
        if self.domain.startswith("AppDomainPlugin-"):
            return "拡張機能"
        return "アプリ"

    @property
    def name(self) -> str:
        for p in APP_PREFIXES:
            if self.domain.startswith(p):
                return self.domain[len(p):]
        return self.domain


def find_device_dir(path: Path) -> Path:
    """選ばれたフォルダか、その直下から Manifest.db のあるフォルダを探す。"""
    if (path / "Manifest.db").exists():
        return path
    candidates = [p for p in path.iterdir() if (p / "Manifest.db").exists()] if path.is_dir() else []
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise FileNotFoundError("Manifest.db が見つかりません。バックアップのフォルダを選んでください。")
    raise ValueError("バックアップが複数あります。端末ごとのフォルダ（UDID 名）を選んでください。")


def is_encrypted(device_dir: Path) -> bool:
    import plistlib

    with open(device_dir / "Manifest.plist", "rb") as f:
        return bool(plistlib.load(f).get("IsEncrypted", False))


def _file_size(blob: bytes | None) -> int:
    if not blob:
        return 0
    import plistlib

    try:
        data = plistlib.loads(blob)
        objs = data["$objects"]
        top = objs[data["$top"]["root"].data]
        return int(top.get("Size", 0))
    except Exception:
        return 0


class Backup:
    """暗号化なし／ありのバックアップを同じ手順で扱う。"""

    def __init__(self, device_dir: Path, password: str | None = None):
        self.dir = device_dir
        self.encrypted = is_encrypted(device_dir)
        self._enc = None
        if self.encrypted:
            if not password:
                raise ValueError("このバックアップは暗号化されています。パスワードが必要です。")
            try:
                from iphone_backup_decrypt import EncryptedBackup
            except ImportError as e:
                raise RuntimeError("暗号化バックアップには iphone_backup_decrypt が必要です（pip install iphone_backup_decrypt）。") from e
            self._enc = EncryptedBackup(backup_directory=str(device_dir), passphrase=password)
            self._enc.test_decryption()

    def _rows(self, sql: str, args=()):
        if self._enc:
            with self._enc.manifest_db_cursor() as cur:
                cur.execute(sql, args)
                return cur.fetchall()
        con = sqlite3.connect(f"file:{self.dir / 'Manifest.db'}?mode=ro", uri=True)
        try:
            return con.execute(sql, args).fetchall()
        finally:
            con.close()

    def list_apps(self) -> list[AppEntry]:
        apps: dict[str, AppEntry] = {}
        rows = self._rows(
            "SELECT domain, flags, file FROM Files WHERE domain LIKE 'AppDomain%'"
        )
        for domain, flags, blob in rows:
            if not domain.startswith(APP_PREFIXES):
                continue
            e = apps.setdefault(domain, AppEntry(domain))
            if flags == FLAG_FILE:
                e.files += 1
                e.size += _file_size(blob)
        return sorted(apps.values(), key=lambda a: (a.name.lower(), a.kind))

    def export(self, domain: str, out_root: Path, log=print) -> int:
        dest = out_root / domain
        dest.mkdir(parents=True, exist_ok=True)
        if self._enc:
            n = self._enc.extract_files(domain_like=domain, output_folder=str(dest), preserve_folders=True)
            return int(n or 0)
        rows = self._rows(
            "SELECT fileID, relativePath FROM Files WHERE domain = ? AND flags = ?",
            (domain, FLAG_FILE),
        )
        count = 0
        for file_id, rel in rows:
            src = self.dir / file_id[:2] / file_id
            if not src.exists():
                log(f"  見つからないファイル: {rel}")
                continue
            target = (dest / rel).resolve()
            if dest.resolve() not in target.parents:  # 変なパスで外に書かない
                log(f"  スキップ（不正なパス）: {rel}")
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, target)
            count += 1
        return count


def parse_keep(text: str) -> list[str]:
    return [t.strip() for t in text.replace("、", ",").replace(" ", ",").split(",") if t.strip()]


def keep_domain(domain: str | None, keep: list[str]) -> bool:
    """指定 ID を含むアプリ領域だけ残す（group.<ID> などの共有領域も含めるため部分一致）。"""
    return bool(domain) and domain.startswith(APP_PREFIXES) and any(k in domain for k in keep)


def prune_to_apps(device_dir: Path, keep: list[str], password: str = "", log=print) -> int:
    """バックアップから指定アプリ以外のデータを削除し、Manifest.db も書き換える。残した数を返す。"""
    from pymobiledevice3.services.mobilebackup2 import Mobilebackup2Service

    kept = Backup(device_dir, password or None).list_apps()
    kept = [a.domain for a in kept if keep_domain(a.domain, keep)]
    if not kept:
        raise ValueError("指定したアプリがバックアップ内に見つかりません。削除は行っていません。")
    for d in kept:
        log(f"  残す: {d}")
    Mobilebackup2Service.prune_backup_directory(
        device_dir, lambda f: keep_domain(f.domain, keep), password=password
    )
    return len(kept)


def human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def helper_command(*args: str) -> list[str]:
    """iPhone との通信は別プロセスで行う（画面が固まらないように）。"""
    return [sys.executable, "-W", "ignore", str(Path(__file__).resolve()), *args]


async def _device_apps() -> None:
    import json

    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.services.installation_proxy import InstallationProxyService

    lockdown = await create_using_usbmux()
    apps = await InstallationProxyService(lockdown=lockdown).get_apps(application_type="User")
    out = [
        {"id": bid, "name": info.get("CFBundleDisplayName") or info.get("CFBundleName") or bid}
        for bid, info in apps.items()
    ]
    out.sort(key=lambda a: a["name"].lower())
    print("APPS " + json.dumps(out, ensure_ascii=False), flush=True)


NEED_PASSWORD_RC = 3
FAKE_FREE_SPACE = 2 * 1024**4  # 2TB（選んだアプリだけ保存するとき iPhone に伝える空き容量）


def device_path_matcher(keep: list[str], apps: dict) -> tuple[list[str], "callable"]:
    """選んだアプリのデータ置き場（コンテナのパス）を集め、端末側パスで判定する関数を返す。"""
    markers: list[str] = []
    for bid, info in apps.items():
        hit = any(k in bid for k in keep)
        groups = info.get("GroupContainers") or {}
        for gid, gpath in groups.items():
            if hit or any(k in gid for k in keep):
                markers.append(str(gpath).rstrip("/") + "/")
        if hit:
            for key in ("Container", "Path"):
                if info.get(key):
                    markers.append(str(info[key]).rstrip("/") + "/")
            home = (info.get("EnvironmentVariables") or {}).get("HOME")
            if home:
                markers.append(str(home).rstrip("/") + "/")
    markers = sorted(set(markers))
    # /private/var と /var の表記ゆれを吸収
    norm = sorted({m.replace("/private/var/", "/var/") for m in markers})

    def match(device_name: str | None) -> bool:
        if not device_name:
            return False
        d = device_name.replace("/private/var/", "/var/")
        return any(m in d or m.rstrip("/") == d for m in norm) or any(k in d for k in keep)

    return norm, match


async def _device_backup(dest: str, keep: list[str] | None = None) -> int:
    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.services import device_link
    from pymobiledevice3.services.installation_proxy import InstallationProxyService
    from pymobiledevice3.services.mobilebackup2 import Mobilebackup2Service

    lockdown = await create_using_usbmux()
    last = [-1]

    def progress(p: float) -> None:
        if int(p) != last[0]:
            last[0] = int(p)
            print(f"PROGRESS {p:.0f}", flush=True)

    Path(dest).mkdir(parents=True, exist_ok=True)
    password = os.environ.get("BACKUP_PASSWORD", "")
    filter_cb = None
    if keep:
        apps = await InstallationProxyService(lockdown=lockdown).get_apps(application_type="Any")
        markers, match = device_path_matcher(keep, apps)
        if not markers:
            raise ValueError("選んだアプリが iPhone 内に見つかりません。")
        print(f"選んだアプリのデータ置き場: {len(markers)} か所", flush=True)
        stats = {"kept": 0, "dropped": 0, "samples": []}

        def filter_cb(f) -> bool:
            if f.domain is not None:  # 受信後の Manifest.db 整理
                return keep_domain(f.domain, keep)
            ok = match(f.device_name)
            stats["kept" if ok else "dropped"] += 1
            if not ok and len(stats["samples"]) < 3 and f.device_name:
                stats["samples"].append(f.device_name)
            return ok

        # PC の空きが少なくても iPhone がバックアップを断らないよう、大きめの空きを伝える
        async def fake_free(self, _message) -> None:
            self._reported_free_space = FAKE_FREE_SPACE
            await self.status_response(0, status_dict=FAKE_FREE_SPACE)

        device_link.DeviceLink.get_free_disk_space = fake_free

    async with Mobilebackup2Service(lockdown) as client:
        if keep and not password and await client.get_will_encrypt():
            print("NEED_PASSWORD", flush=True)
            return NEED_PASSWORD_RC
        await client.backup(
            full=True,
            backup_directory=dest,
            progress_callback=progress,
            filter_callback=filter_cb,
            patch_manifest=bool(keep),
            password=password,
        )
    if keep:
        print(f"保存したファイル: {stats['kept']} / 捨てたファイル: {stats['dropped']}", flush=True)
        if stats["kept"] == 0:
            print("選んだアプリのファイルを判別できませんでした。次の行を写真で送ってください:", flush=True)
            for sname in stats["samples"]:
                print(f"  例: {sname}", flush=True)
    return 0


# ---------------------------------------------------------------- 画面


def run_gui() -> None:
    import tkinter as tk
    from tkinter import filedialog, messagebox, simpledialog, ttk

    root = tk.Tk()
    root.title("iPhone アプリ別バックアップ")
    root.geometry("820x600")

    state: dict = {"backup": None}
    msgs: "queue.Queue[str]" = queue.Queue()

    def log(s: str) -> None:
        msgs.put(s)

    def pump() -> None:
        while not msgs.empty():
            text.insert("end", msgs.get() + "\n")
            text.see("end")
        root.after(100, pump)

    def busy(on: bool) -> None:
        for b in (btn_apps, btn_backup, btn_open, btn_export):
            b.config(state="disabled" if on else "normal")
        status_var.set("処理中…（終わるまでボタンは押せません）" if on else "")

    def run_helper(args: list[str], on_line, extra_env: dict | None = None) -> int:
        proc = subprocess.Popen(
            helper_command(*args),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env={**os.environ, "PYTHONIOENCODING": "utf-8", **(extra_env or {})},
        )
        for line in proc.stdout:
            line = line.rstrip()
            if line and not on_line(line):
                log(line)
        return proc.wait()

    def on_select(_event=None) -> None:
        # iPhone のアプリ一覧から選んだら、①で残すアプリ欄に入れる
        if state.get("mode") == "device":
            keep_var.set(", ".join(tree.selection()))

    # 0. iPhone のアプリ一覧
    def do_apps():
        log("iPhone のアプリ一覧を読み込みます（ロック解除・「信頼」を許可してください）。")

        def work():
            import json

            found: list = []

            def on_line(line: str) -> bool:
                if line.startswith("APPS "):
                    found.extend(json.loads(line[5:]))
                    return True
                return False

            rc = run_helper(["_apps"], on_line)
            if rc != 0:
                log("読み込みに失敗しました。USB 接続とロック解除を確認してください。")
                return

            def fill():
                state["mode"] = "device"
                tree.heading("name", text="アプリ名（Bundle ID）")
                tree.delete(*tree.get_children())
                for a in found:
                    tree.insert("", "end", iid=a["id"], values=(f'{a["name"]}  ({a["id"]})', "iPhone 内", "", ""))
                log(f"{len(found)} 個のアプリ。残したいアプリを選んでから ① を押してください（Ctrl+クリックで複数）。")

            root.after(0, fill)

        in_thread(work)

    def in_thread(fn):
        def wrapper():
            busy(True)
            try:
                fn()
            except Exception as e:  # 画面に出す
                log(f"エラー: {e}")
            finally:
                root.after(0, lambda: busy(False))

        threading.Thread(target=wrapper, daemon=True).start()

    # 1. バックアップ作成
    def do_backup():
        keep = parse_keep(keep_var.get())
        if keep and not messagebox.askokcancel(
            "確認", "次を含むアプリのデータだけを保存します（それ以外は受け取りながら捨てます）:\n"
            + "\n".join(keep)
            + "\n\n※既存のバックアップと同じフォルダは選ばないでください。"
            + "\n※保存先には、選んだアプリの容量分の空きが必要です。"
        ):
            return
        dest = filedialog.askdirectory(title="バックアップの保存先フォルダ")
        if not dest:
            return
        log("iPhone のロックを解除し、「このコンピュータを信頼」を許可してください。")
        log("バックアップ中は USB を抜かないでください。容量によっては数十分かかります。")

        def work():
            def on_line(line: str) -> bool:
                if line.startswith("PROGRESS "):
                    v = float(line.split()[1])
                    root.after(0, lambda: (progress_var.set(v), status_var.set(f"バックアップ中… {v:.0f}%")))
                    return True
                return line == "NEED_PASSWORD"

            def ask_password() -> str:
                answer: dict = {}
                done = threading.Event()

                def ask():
                    answer["pw"] = simpledialog.askstring(
                        "パスワード", "iPhone のバックアップは暗号化されています。パスワードを入力",
                        show="*", parent=root)
                    done.set()

                root.after(0, ask)
                done.wait()
                return answer.get("pw") or ""

            root.after(0, lambda: progress_var.set(0))
            args = ["_backup", dest] + ([",".join(keep)] if keep else [])
            password = ""
            rc = run_helper(args, on_line)
            if rc == NEED_PASSWORD_RC:
                password = ask_password()
                if not password:
                    log("パスワード未入力のため中止しました。")
                    return
                rc = run_helper(args, on_line, {"BACKUP_PASSWORD": password})
            log("バックアップ完了。" if rc == 0 else f"バックアップ失敗（終了コード {rc}）")
            if rc != 0:
                return
            if keep:
                device_dir = find_device_dir(Path(dest))
                log("残ったデータを確認しています…")
                n = prune_to_apps(device_dir, keep, password, log)
                log(f"{n} 件のアプリ領域だけを残しました。")
            root.after(0, lambda: load(Path(dest)))

        in_thread(work)

    # 2. バックアップを開く
    def load(path: Path):
        try:
            device_dir = find_device_dir(path)
            password = None
            if is_encrypted(device_dir):
                password = simpledialog.askstring("パスワード", "バックアップのパスワード", show="*", parent=root)
                if not password:
                    return
        except Exception as e:
            messagebox.showerror("開けません", str(e))
            return

        def work():
            log(f"読み込み中: {device_dir}")
            b = Backup(device_dir, password)
            apps = b.list_apps()
            state["backup"] = b

            def fill():
                state["mode"] = "backup"
                tree.heading("name", text="Bundle ID / グループ")
                tree.delete(*tree.get_children())
                for a in apps:
                    tree.insert("", "end", iid=a.domain, values=(a.name, a.kind, a.files, human(a.size)))
                log(f"{len(apps)} 件のアプリ領域が見つかりました。")

            root.after(0, fill)

        in_thread(work)

    def do_open():
        path = filedialog.askdirectory(title="バックアップのフォルダ（UDID 名のフォルダかその親）")
        if path:
            load(Path(path))

    # 3. 書き出し
    def do_export():
        b = state["backup"]
        sel = tree.selection()
        if not b or not sel or state.get("mode") != "backup":
            messagebox.showinfo("書き出し", "バックアップを開いて、アプリを選んでください。")
            return
        out = filedialog.askdirectory(title="書き出し先フォルダ")
        if not out:
            return

        def work():
            for domain in sel:
                n = b.export(domain, Path(out), log)
                log(f"{domain}: {n} ファイル書き出し")
            log(f"完了: {out}")

        in_thread(work)

    bar = ttk.Frame(root, padding=8)
    bar.pack(fill="x")
    btn_apps = ttk.Button(bar, text="⓪ iPhone のアプリ一覧", command=do_apps)
    btn_apps.pack(side="left", padx=4)
    btn_backup = ttk.Button(bar, text="① iPhone をバックアップ", command=do_backup)
    btn_open = ttk.Button(bar, text="② バックアップを開く", command=do_open)
    btn_export = ttk.Button(bar, text="③ 選んだアプリを書き出す", command=do_export)
    for b in (btn_backup, btn_open, btn_export):
        b.pack(side="left", padx=4)

    opt = ttk.Frame(root, padding=(8, 0))
    opt.pack(fill="x")
    ttk.Label(opt, text="①で残すアプリ（Bundle ID、カンマ区切り。空なら全部）:").pack(side="left")
    keep_var = tk.StringVar()
    ttk.Entry(opt, textvariable=keep_var, width=45).pack(side="left", padx=4, fill="x", expand=True)

    cols = ("name", "kind", "files", "size")
    tree = ttk.Treeview(root, columns=cols, show="headings", selectmode="extended", height=16)
    for c, label, w in zip(cols, ("Bundle ID / グループ", "種類", "ファイル数", "サイズ"), (460, 110, 90, 100)):
        tree.heading(c, text=label)
        tree.column(c, width=w, anchor="w" if c == "name" else "center")
    tree.pack(fill="both", expand=True, padx=8)
    tree.bind("<<TreeviewSelect>>", on_select)

    progress_var = tk.DoubleVar()
    ttk.Progressbar(root, variable=progress_var, maximum=100).pack(fill="x", padx=8, pady=(6, 0))
    status_var = tk.StringVar()
    ttk.Label(root, textvariable=status_var).pack(anchor="w", padx=8)

    text = tk.Text(root, height=10)
    text.pack(fill="both", padx=8, pady=8)
    log("手順: ⓪ でアプリ一覧 → 残すアプリを選ぶ → ① でバックアップ → ③ で書き出し")
    log("Ctrl/Shift+クリックで複数選べます。共有グループ（group.〜）も一緒に書き出すと漏れが減ります。")

    pump()
    root.mainloop()


def main(argv: list[str]) -> int:
    # コマンドでも使える: app_backup.py list <フォルダ> / export <フォルダ> <Bundle ID> <書き出し先>
    #                     / prune <フォルダ> <Bundle ID,...>（指定アプリ以外を削除）
    if argv[:1] == ["_apps"]:
        import asyncio

        asyncio.run(_device_apps())
        return 0
    if len(argv) >= 2 and argv[0] == "_backup":
        import asyncio

        return asyncio.run(_device_backup(argv[1], parse_keep(argv[2]) if len(argv) > 2 else None))
    if len(argv) >= 3 and argv[0] == "prune":
        n = prune_to_apps(find_device_dir(Path(argv[1])), parse_keep(argv[2]), os.environ.get("BACKUP_PASSWORD", ""))
        print(f"{n} 件のアプリ領域を残しました")
        return 0
    if len(argv) >= 2 and argv[0] in ("list", "export"):
        pw = os.environ.get("BACKUP_PASSWORD")
        b = Backup(find_device_dir(Path(argv[1])), pw)
        if argv[0] == "list":
            for a in b.list_apps():
                print(f"{a.domain}\t{a.files}\t{human(a.size)}")
            return 0
        if len(argv) < 4:
            print("使い方: export <バックアップ> <Bundle ID またはドメイン> <書き出し先>")
            return 2
        target = argv[2]
        domains = [a.domain for a in b.list_apps() if a.domain == target or a.name == target]
        if not domains:
            print(f"見つかりません: {target}")
            return 1
        for d in domains:
            print(f"{d}: {b.export(d, Path(argv[3]))} ファイル")
        return 0
    run_gui()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception as e:
        print(f"エラー: {e}")
        sys.exit(1)
