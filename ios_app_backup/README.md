# iPhone アプリ別バックアップ

USB でつないだ iPhone を PC にバックアップし、アプリごとのデータを書き出すツールです。

## 準備（Windows）
1. Python 3.10 以降を入れる（python.org のインストーラーで「Add to PATH」にチェック）
2. Microsoft Store の「Apple Devices」（または iTunes）を入れる（USB ドライバーのため）
3. `start_windows.bat` をダブルクリック

Mac は `pip3 install -r requirements.txt` → `python3 app_backup.py`。

## 使い方
1. **① iPhone をバックアップ**: 保存先を選ぶ → iPhone で「信頼」とパスコード入力
2. **② バックアップを開く**: 作ったフォルダ（または既存の Finder/iTunes バックアップ）を選ぶ
3. **③ 選んだアプリを書き出す**: 一覧から選んで書き出し先を指定

暗号化バックアップはパスワードを聞かれます。

## 注意
- **アプリ単位で iPhone に戻すことはできません。** iOS の制約で、戻すのはバックアップ全体の復元だけです。書き出したデータは保存・閲覧用です。
- アプリのデータ移行は、各アプリの公式の引き継ぎ機能を使うのが確実です。
- 全体を復元すると、アプリのデータも、暗号化バックアップならキーチェーンも元に戻ります。

## コマンドでの使用
```
python app_backup.py list <バックアップ>
python app_backup.py export <バックアップ> <Bundle ID> <書き出し先>
```
暗号化バックアップは環境変数 `BACKUP_PASSWORD` にパスワードを入れてください。
