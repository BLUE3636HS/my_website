# my_website 作業引き継ぎ

2026-11-09 時点。リポジトリ直下の [AGENTS.md](AGENTS.md) も参照すること。

Neon 版（旧 `neon_version/`）は使用しないことになり、2026-11-09 にリポジトリから削除した。必要になった場合は Git 履歴（`982c5d4` 以前）から参照できる。

## プロジェクトと構成

学校向けの FastAPI アプリ。生徒・教員・管理者のログイン、研究提出、設備・工房・メンターの予約、通知、コミュニティなどを提供する。画面は Jinja2 と CSS・JavaScript で構成する。アプリ本体は `main/` ディレクトリ（SQLite 版）にあり、Git の `main` ブランチとは別物。

| パス | 役割 |
| --- | --- |
| `main/main.py` | ASGI エントリーポイント（`main:app`）。アプリ生成、認証ミドルウェア（`LoginCheckMiddleware`）、ルーター登録、定期処理。画面・API は下記の機能別モジュールに分割済みで、テストが `main.<名前>` で参照できるよう main.py から再公開している。 |
| `main/schema.py` | 起動時の SQLite スキーマ作成・更新（`initialize_database`、設備カタログ・予約枠の初期化）。 |
| `main/app_context.py` | 機能別モジュールが `ctx.DATABASE_PATH` / `ctx.templates` などを実行時に main から参照する窓口。テストが `patch.object(main, "DATABASE_PATH", ...)` で差し替えても反映される。 |
| `main/csrf.py` | CSRF トークンの発行・検証（`issue_csrf_token` / `is_valid_csrf` / `require_csrf`）。セッションのキー名は画面ごとに呼び出し側が渡す。 |
| `main/auth_routes.py`、`dashboard_routes.py`、`reservation_routes.py`、`equipment_routes.py`、`community.py`、`notification_routes.py`、`mypage_routes.py`、`teacher_routes.py`、`admin_routes.py` | main.py から分割した画面・API（ログイン/登録、ダッシュボード、部屋予約と管理者の予約枠、設備予約と設備カタログ、コミュニティ、お知らせ、生徒マイページ、先生画面、管理者の一覧・アカウント管理）。各ファイルは `router = APIRouter()` を持ち、main.py の末尾で登録する。URL・メソッドは分割前と同一。 |
| `main/database/database.db`、`main/uploads/` | 既存データとアップロード。ローカル起動はこのデータを使う。 |
| `main/admin_management.py`、`school_registration.py`、`school_features.py`、`student_custom_fields.py`（いずれも `main/` 配下） | 管理者権限、学校登録、学校別の機能設定、生徒の追加項目。 |
| `main/tekne_chat.py`、`main/static/tekne_chat/chat.js` | TEKNE チャットの HTTP API、WebSocket、画面側の同期。 |
| `main/group_reports.py`、`main/static/group_report.js` | グループレポートの共同編集、編集ロック、版保存、PDF。 |
| `main/report_reviews.py`、`main/templates/teacher/report_review*.html`、`main/static/teacher/report_review.js` | 成果レポートの提出日（定期自動保存日に名前を付けて指定）、生徒の提出・期限での自動提出、先生のレビュー（ロック・返却・要再提出）、期限前リマインド、提出版のZIP一括ダウンロード。期限処理とリマインドは `main.py` の定期処理（5分ごと）で動く。 |
| `main/workspace_frames.py`、`main/templates/teacher/workspace_frames.html`、`main/templates/teacher/_frame_filter.html` | ワークスペースの枠（例：2026年度 2年生 理数科）。表 `workspace_frame` と `tekne_chat_group.frame_id`（NULL＝枠なし）。枠の作成・変更・削除と先生画面からの付け替えは super_teacher のみ（削除するとワークスペースは枠なしに戻る）。生徒はワークスペースのメンバーなら設定画面でいつでも枠を変えられる。「グループ成果レポート」「成果レポート提出・レビュー」は `?frame=all／none／枠ID` で絞り込む。自動保存日・提出日は枠ごと（`group_report_snapshot_day`／`group_report_submission_day` の `frame_id`、0＝枠なし。提出は `group_report_submission.round_frame` に元の枠が残る）。日付がある枠は削除できない。レポート項目は学校単位のまま。 |
| `main/studies.py`、`study_pdf.py`、`study_images.py`、`template_management.py` | 研究提出のデータ、PDF 生成、画像処理、研究テンプレート管理。 |
| `main/mentor_reservations.py`、`notifications.py`、`mypage_calendar.py`、`google_calendar.py` | メンター予約、通知、マイページの予定、Google Calendar 連携。 |
| `main/templates/`、`static/`、`csv/`、`assets/fonts/` | HTML テンプレート、CSS・JS、設備等の定義、PDF 生成用フォント。 |
| `main/tests/`、`main/scripts/create_reservation_reminders.py` | unittest と、外部から定期実行する前日予約通知。 |

## 起動とテスト（Windows PowerShell）

各コードブロックはリポジトリ直下から実行する。Python の基準は `main/runtime.txt`（3.12.10）。`py -3.12` で選べない場合は該当バージョンの `python.exe` のフルパスに置き換える。既存の venv を使う場合は先に `--version` と依存関係（`pypdf` など）を確認する。

```powershell
py -3.12 -m venv .\main\.venv
.\main\.venv\Scripts\python.exe -m pip install -r .\main\requirements-dev.txt
Set-Location .\main
.\.venv\Scripts\python.exe -m uvicorn main:app --reload --port 8000
```

### 自動テスト

テストには `main.py` を import するものがあり、その時点で DB 初期化が走る。既存の DB・アップロードを含まない作業コピーを用意し、そのコピーの `main/database/` に空のテスト DB を作らせる。下記コマンドは作業コピーから実行する。

```powershell
Push-Location .\main
New-Item -ItemType Directory -Force .\database | Out-Null
.\.venv\Scripts\python.exe -m unittest discover -s tests -q
# TEKNE チャットとグループレポートの確認
.\.venv\Scripts\python.exe -m unittest discover -s tests -p 'test_tekne_chat.py' -v
.\.venv\Scripts\python.exe -m unittest discover -s tests -p 'test_group_reports.py' -v
Pop-Location
```

## 今後の検討事項

Neon 版の削除に伴い、以下の方針は未定。

| 項目 | 現状 |
| --- | --- |
| 公開先（Vercel など） | SQLite ファイルとローカルの `uploads/` に永続化しているため、サーバーレス環境ではそのまま運用できない。DB と保存先を決める必要がある。 |
| ファイル保存先（Vercel Blob など） | 未実装。現行はローカルの `main/uploads/`。 |
| WebSocket → HTTP ポーリング | 未実装。チャットは `/ws/tekne-chat/{group_id}`、グループレポートは `/ws/group-reports/{group_id}` を使う。チャットの `GET /tekne-chat/api/groups/{group_id}/messages` は `before_id` / `after_id` に対応済み。新着 ID だけでは編集・削除を拾えない。グループレポートの編集ロックは DB 管理だが、解除は WebSocket 切断時に行うため、ポーリング化するなら期限切れによる解除が必要。 |

## 既知の問題

- `main/.test-tmp/` と `main/tmp/` にテストの残骸（DB、`.session_secret` を含む）がコミットされている。
- 2026-11-23 に Python の unittest（335件）と JS テストを修正し、全件通る状態にした（Windows では SQLite 接続を閉じないと一時 DB を削除できない点に注意）。`tests/test_template_builder.cjs` だけは `playwright` が必要なため通常の実行対象外。

## 作業上の制約

- 既存 SQLite の DB・ファイルを上書き、削除しない。
- 既存の機能とデータを保護する。既存 API の URL・メソッド・入力・応答、認証・認可、セッション、CSRF、予約の在庫と重複防止を維持する。既存 WebSocket 利用者への影響も確認する。
- 添付は非公開のまま扱い、認可済みの配信経路を維持する。保存失敗時に成功表示や参照切れを残さない。
- 本番 DB・本番 Storage を開発用テストに使わない。環境変数の値、資格情報、接続文字列をリポジトリやログに書かない。
- DB・API・競合処理は自動テストで確認する。ブラウザでの表示や共同編集の操作確認は、実装後に短い「ユーザー確認項目」にまとめる。

## 環境変数名

| 用途 | 名前 |
| --- | --- |
| Google Calendar 連携を有効にする場合 | `GOOGLE_CALENDAR_CLIENT_ID`、`GOOGLE_CALENDAR_CLIENT_SECRET`、`GOOGLE_CALENDAR_REFRESH_TOKEN`、`GOOGLE_CALENDAR_ID` |
| セッション鍵を明示する場合 | `SESSION_SECRET` |
