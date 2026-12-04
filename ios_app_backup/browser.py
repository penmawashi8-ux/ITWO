"""iPhone の中身を見て、選んだファイルを PC に保存するツール（Windows / Mac 用）

見られる場所（iOS の制限でこれ以外は見られません）
  - iPhone のメディア領域: 写真・動画（DCIM）、ダウンロード、一部アプリの書き出しなど
  - 「ファイル共有」に対応したアプリの書類フォルダ（Documents）
見られないもの
  - 多くのアプリの内部データ（ログイン情報・設定・セーブデータなど）
"""

from __future__ import annotations

import asyncio
import posixpath
import queue
import sys
import threading
from pathlib import Path

MEDIA = "__media__"


class Device:
    """iPhone との通信を専用スレッドの asyncio で行い、画面からは同期的に呼ぶ。"""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.lockdown = None
        self.afc = None
        self.source = None
        self.start = "/"
        self.errors: list[str] = []

    def call(self, coro, timeout: float | None = None):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    async def _connect(self):
        from pymobiledevice3.lockdown import create_using_usbmux

        if self.lockdown is None:
            self.lockdown = await create_using_usbmux()

    async def _apps(self) -> list[dict]:
        from pymobiledevice3.services.installation_proxy import InstallationProxyService

        await self._connect()
        apps = await InstallationProxyService(lockdown=self.lockdown).get_apps(application_type="User")
        out = [
            {
                "id": bid,
                "name": info.get("CFBundleDisplayName") or info.get("CFBundleName") or bid,
                "sharing": bool(info.get("UIFileSharingEnabled")),
            }
            for bid, info in apps.items()
        ]
        out.sort(key=lambda a: (not a["sharing"], a["name"].lower()))
        return out

    async def _open(self, source: str) -> str:
        """見る場所を切り替える。戻り値は何が見えているかの説明。"""
        from pymobiledevice3.services.afc import AfcService
        from pymobiledevice3.services.house_arrest import HouseArrestService

        await self._connect()
        if self.afc is not None:
            try:
                await self.afc.close()
            except Exception:
                pass
            self.afc = None
        if source == MEDIA:
            afc = AfcService(self.lockdown)
            await afc.__aenter__()
            self.afc, self.source, self.start = afc, source, "/"
            return "iPhone のメディア領域"
        self.errors = []
        for documents_only, label in ((False, "アプリの中身すべて"), (True, "アプリの書類フォルダ")):
            svc = None
            try:
                svc = await HouseArrestService.create(self.lockdown, bundle_id=source, documents_only=documents_only)
                await svc.__aenter__()
                # 開けても中を読めないことがあるので、実際に読めるか確かめる
                for start in ("/", "/Documents"):
                    try:
                        await svc.listdir(start)
                    except Exception as e:
                        self.errors.append(f"{label} {start}: {e}")
                        continue
                    self.afc, self.source, self.start = svc, source, start
                    return label
            except Exception as e:
                self.errors.append(f"{label}: {e}")
            if svc is not None:
                try:
                    await svc.close()
                except Exception:
                    pass
        raise RuntimeError("このアプリの中身は iOS の制限で見られません（ファイル共有に非対応）。")

    async def _list(self, path: str) -> list[dict]:
        items = []
        for name in await self.afc.listdir(path):
            if name in (".", ".."):
                continue
            full = posixpath.join(path, name)
            try:
                st = await self.afc.stat(full)
            except Exception:
                continue
            items.append(
                {
                    "name": name,
                    "path": full,
                    "dir": st.get("st_ifmt") == "S_IFDIR",
                    "size": int(st.get("st_size", 0)),
                    "mtime": st.get("st_mtime"),
                }
            )
        items.sort(key=lambda i: (not i["dir"], i["name"].lower()))
        return items

    async def _pull(self, path: str, dest: str, on_file) -> None:
        await self.afc.pull(path, dest, callback=lambda s, d: on_file(s), progress_bar=False, ignore_errors=True)

    # 画面から呼ぶ同期版
    def apps(self):
        return self.call(self._apps())

    def open(self, source):
        return self.call(self._open(source))

    def list(self, path):
        return self.call(self._list(path))

    def pull(self, path, dest, on_file):
        return self.call(self._pull(path, dest, on_file))


def human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def run_gui() -> None:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    root = tk.Tk()
    root.title("iPhone の中身を見る")
    root.geometry("900x640")

    dev = Device()
    msgs: "queue.Queue" = queue.Queue()
    state = {"path": "/", "sources": [], "items": {}}

    log_path = Path(__file__).with_name("browser_log.txt")

    def log(s: str) -> None:
        msgs.put(("log", s))
        try:
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(s + "\n")
        except OSError:
            pass

    def ui(fn) -> None:
        msgs.put(("ui", fn))

    def pump() -> None:
        while not msgs.empty():
            kind, v = msgs.get()
            if kind == "log":
                text.insert("end", v + "\n")
                text.see("end")
            else:
                v()
        root.after(100, pump)

    def busy(on: bool, msg: str = "") -> None:
        for w in (btn_connect, btn_up, btn_save, btn_reload, combo):
            w.config(state="disabled" if on else ("readonly" if w is combo else "normal"))
        status_var.set(msg if on else "")

    def in_thread(fn, msg: str = "処理中…") -> None:
        busy(True, msg)

        def wrapper():
            try:
                fn()
            except Exception as e:
                log(f"エラー: {e}")
            finally:
                ui(lambda: busy(False))

        threading.Thread(target=wrapper, daemon=True).start()

    # 接続して見る場所の一覧を作る
    def do_connect():
        log("iPhone のロックを解除し、「このコンピュータを信頼」を許可してください。")

        def work():
            apps = dev.apps()
            sources = [(MEDIA, "iPhone のメディア（写真・動画・ダウンロードなど）")]
            for a in apps:
                mark = "【見られる】" if a["sharing"] else "　"
                sources.append((a["id"], f"{mark} {a['name']}  ({a['id']})"))

            def fill():
                state["sources"] = sources
                combo["values"] = [label for _, label in sources]
                combo.current(0)
                log(f"接続しました。アプリ {len(apps)} 個（【見られる】= 中身を見られる可能性が高いアプリ。一覧の上のほうに並びます）")

            ui(fill)
            log(f"表示中: {dev.open(MEDIA)}")
            load("/")

        in_thread(work, "接続中…")

    def choose_source(_event=None):
        i = combo.current()
        if i < 0:
            return
        source, name = state["sources"][i]
        tree.delete(*tree.get_children())
        state["items"] = {}
        path_var.set("")

        def work():
            log(f"開いています: {name.strip()}")
            try:
                label = dev.open(source)
            except Exception as e:
                for d in getattr(dev, "errors", []):
                    log(f"  詳細: {d}")
                raise e
            log(f"表示中: {label}")
            load(dev.start)

        in_thread(work, "開いています…")

    def load(path: str):
        items = dev.list(path)

        def fill():
            state["path"] = path
            state["items"] = {it["path"]: it for it in items}
            path_var.set(path)
            tree.delete(*tree.get_children())
            for it in items:
                date = it["mtime"].strftime("%Y-%m-%d %H:%M") if it["mtime"] else ""
                tree.insert(
                    "",
                    "end",
                    iid=it["path"],
                    values=(("[フォルダ] " if it["dir"] else "") + it["name"], "" if it["dir"] else human(it["size"]), date),
                )

        ui(fill)

    def open_item(_event=None):
        sel = tree.focus()
        it = state["items"].get(sel)
        if it and it["dir"]:
            in_thread(lambda: load(it["path"]), "読み込み中…")

    def go_up():
        if not state["path"]:
            return
        parent = posixpath.dirname(state["path"].rstrip("/")) or "/"
        in_thread(lambda: load(parent), "読み込み中…")

    def reload():
        in_thread(lambda: load(state["path"]), "読み込み中…")

    def save():
        sel = tree.selection()
        if not sel:
            messagebox.showinfo("保存", "保存したいファイルやフォルダを選んでください（Ctrl+クリックで複数）。")
            return
        dest = filedialog.askdirectory(title="PC の保存先フォルダ")
        if not dest:
            return

        def work():
            count = [0]

            def on_file(src):
                count[0] += 1
                if count[0] % 20 == 0:
                    ui(lambda n=count[0]: status_var.set(f"保存中… {n} ファイル"))

            for p in sel:
                log(f"保存中: {p}")
                dev.pull(p, dest, on_file)
            log(f"保存しました: {count[0]} ファイル → {dest}")

        in_thread(work, "保存中…")

    # 画面の部品
    top = ttk.Frame(root, padding=8)
    top.pack(fill="x")
    btn_connect = ttk.Button(top, text="① iPhone に接続", command=do_connect)
    btn_connect.pack(side="left")
    ttk.Label(top, text="  見る場所:").pack(side="left")
    combo = ttk.Combobox(top, state="readonly", width=70)
    combo.pack(side="left", fill="x", expand=True, padx=4)
    combo.bind("<<ComboboxSelected>>", choose_source)

    nav = ttk.Frame(root, padding=(8, 0))
    nav.pack(fill="x")
    btn_up = ttk.Button(nav, text="↑ 上へ", command=go_up)
    btn_up.pack(side="left")
    btn_reload = ttk.Button(nav, text="更新", command=reload)
    btn_reload.pack(side="left", padx=4)
    path_var = tk.StringVar(value="/")
    ttk.Label(nav, textvariable=path_var).pack(side="left", padx=8)
    btn_save = ttk.Button(nav, text="② 選んだものを PC に保存", command=save)
    btn_save.pack(side="right")

    cols = ("name", "size", "date")
    tree = ttk.Treeview(root, columns=cols, show="headings", selectmode="extended")
    for c, label, w in zip(cols, ("名前", "サイズ", "更新日時"), (560, 110, 160)):
        tree.heading(c, text=label)
        tree.column(c, width=w, anchor="w" if c == "name" else "center")
    tree.pack(fill="both", expand=True, padx=8, pady=6)
    tree.bind("<Double-1>", open_item)
    tree.bind("<Return>", open_item)
    tree.bind("<BackSpace>", lambda e: go_up())

    status_var = tk.StringVar()
    ttk.Label(root, textvariable=status_var).pack(anchor="w", padx=8)
    logf = ttk.Frame(root)
    logf.pack(fill="x", padx=8, pady=(0, 8))
    text = tk.Text(logf, height=8)
    sb = ttk.Scrollbar(logf, command=text.yview)
    text.config(yscrollcommand=sb.set)
    sb.pack(side="right", fill="y")
    text.pack(side="left", fill="x", expand=True)
    log("手順: ① で接続 → 見る場所を選ぶ → フォルダはダブルクリックで開く → 選んで ② で保存")
    log("処理中はボタンが灰色になります（故障ではありません）。")

    busy(False)
    for w in (btn_up, btn_save, btn_reload, combo):
        w.config(state="disabled")
    pump()
    root.mainloop()


if __name__ == "__main__":
    try:
        run_gui()
    except Exception as e:
        print(f"エラー: {e}")
        sys.exit(1)
