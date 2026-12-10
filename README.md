# codex-quota-starter v0.1.0

Codex の週次利用期間が未開始と思われる状態を検出する、ローカル専用の CLI 試作版。5 時間枠の検出はオプション。GUI、Web サーバー、DB、外部 Python パッケージは不要です。

## 前提・注意

- Python 3.10 以上、公式 Codex CLI、各利用者本人の ChatGPT ログインが必要です。
- 公式 App Server の stdio JSON-RPC を使用します。OAuth トークンや `auth.json` をこのツールが読み取ることはありません。
- ローカル実行のみを想定します。複数社員の認証情報を共有・集約するサーバーとして使用しないでください。
- OpenAI の契約は使用制限の回避を禁止しています。本ツールは既存の通常利用枠の範囲で普通のターンを 1 回送る試作であり、上限変更、制限中の送信、リセット権消費、モデル切替による回避は行いません。この用途が契約上許容されることを会社管理者および必要に応じて OpenAI に確認してから、実送信を有効にしてください。
- 未開始判定は公式に保証されたフラグではなく、観測された時刻の変化に基づく推定です。実アカウント・Windows での動作は未検証です。
- `ordinaryUsageAllowed` などの情報を返さない CLI / 契約では、実送信を停止します。通常枠が利用可能であっても並行利用やモデル別制限によって課金条件が変化する可能性があります。追加料金を完全に排除する保証はなく、必要なら管理者側でも追加クレジット等を無効にしてください。

## 1. 監視モード (デフォルト)

Windows PowerShell:

```powershell
codex --version
codex login status
py -3 quota_starter.py
```

macOS / Linux:

```bash
codex --version
codex login status
python3 quota_starter.py
```

5 分後に同じコマンドを再実行すると、2 回の観測値を比較します。5 時間枠も監視する場合は `--five-hour` を付けます。監視のみの実行ではモデルにリクエストを送信しません。

## 2. 実送信 (管理者による確認・実機検証後のみ)

`--execute` を付けると、対象期間が未開始と推定され、かつ通常利用枠の許可がサーバーから明示された場合に限り、短い通常ターンを 1 回送信します。

```powershell
py -3 quota_starter.py --execute --model YOUR_INCLUDED_MODEL
```

`YOUR_INCLUDED_MODEL` は利用中の契約で通常枠に含まれるモデルの ID に置換してください。API が `normalModelSlug` を返す場合は `--model` を省略できます。異なるモデルへのフォールバックはしません。

5 時間枠も対象にするには、追加で `--five-hour` を指定します。週次と 5 時間枠の両方が未開始なら 1 ターンのみ送信します。週次のみ有効な場合でも、通常ターンが 5 時間枠を開始することはあります。

## 3. Windows タスクスケジューラ

最初は監視モードで登録し、ログを確認してください。Python とスクリプトは絶対パスを指定します。

1. タスクスケジューラで「タスクの作成」。名前は `codex-quota-starter`。
2. 実行ユーザーは Codex にログインした本人。「ユーザーがログオンしているときのみ実行する」を選択。
3. トリガーは毎日、繰り返し間隔 5 分間、継続時間 1 日（または無期限）。
4. 操作は「プログラムの開始」。プログラムは `python.exe` または `py.exe` の絶対パス。`py.exe` の場合、引数は `-3 "C:\Tools\codex-quota-starter\quota_starter.py"`。`python.exe` の場合は `-3` を省略。
5. 設定で「新しいインスタンスを開始しない」を選択。管理者権限での実行は不要です。
6. 手動実行してログを確認します。CLI が見つからない場合は `--codex "C:\...\codex.exe"` を追加します。
7. 動作と契約条件が確認できてから、必要に応じて `--execute --model YOUR_INCLUDED_MODEL` を追加します。

PC の電源 OFF やスリープ中は実行できません。ログオンしていない状態での稼働は認証ストアや Windows のタスク設定によって異なり、この版では未検証です。

## 4. Linux cron (本人の crontab)

例（監視モード）:

```cron
*/5 * * * * /usr/bin/python3 /home/USER/codex-quota-starter/quota_starter.py --codex /path/to/codex
```

実際の絶対パスに置換してください。`sudo` や共用アカウントで実行しないでください。

## 5. 判定と保護

- `account/read` と `account/rateLimits/read` で ChatGPT ログイン、利用者、ワークスペース、通常枠を確認。
- `windowDurationMins` で週次 (10080) と 5 時間 (300) を区別。primary/secondary の位置は固定と仮定しない。
- 同一アカウントの連続する 2 回の観測で、使用率がともに 0%、残り時間が期間全体の約 90 秒以内、かつリセット予定時刻が観測間隔とほぼ同じ分だけ移動した場合のみ未開始と推定。
- 送信直前に通常枠の許可と対象状態を再確認。どちらかの通常枠が 90% 以上、利用不可、または不明なら送信しない。
- 通常の App Server ターンのみ使用。読み取り専用 sandbox、承認なし、ephemeral スレッドを要求し、応答でも確認。既存のユーザー・管理者設定は無視しない。ただし既存の MCP、フック、プラグイン等がある環境では、それらの起動・動作も別途実機で確認すること。
- ローカル排他ロックで二重起動を防止。送信試行は 5 時間に 1 回以下。成功しても次の観測で予定時刻が固定されたかログで確認する。
- 失敗・タイムアウト時は自動送信を停止するラッチを維持。原因確認のうえ、タスクを止め、state.json の `pending_attempt` を `false` に変更して再開する。状態ファイルを削除して試行制限を解除することは推奨しない。
- 同じ OS ユーザーの同じ状態ディレクトリ内のみ排他制御。複数 PC で同一アカウントの実送信を有効にしない。

## 6. ローカル保存

既定: `~/.codex-quota-starter/`

- `state.json`: アカウントのハッシュ、直近の観測値、最終試行時刻、失敗ラッチ。
- `quota-starter.log`: 実行結果。256 KB ごとにローテーション、バックアップ 2 世代。
- `run.lock`: 同時実行防止。

`--state-dir` で変更可能ですが、同じアカウントに対して複数の状態ディレクトリを使用しないでください。認証情報、生のアカウント ID、メールアドレス、モデル応答本文は保存しません。

## 7. テスト

```bash
python -m unittest discover -s tests -v
```

標準ライブラリのみ。実サービスへのリクエストは行いません。

## 参考

- [Codex App Server](https://learn.chatgpt.com/docs/app-server)
- [Rate limit response schema](https://github.com/openai/codex/blob/main/codex-rs/app-server-protocol/schema/typescript/v2/GetAccountRateLimitsResponse.ts)
- [未開始期間の観測挙動に関する第三者資料](https://github.com/onllm-dev/onWatch/blob/main/docs/CODEX_SETUP.md)
- [OpenAI Services Agreement](https://openai.com/policies/services-agreement/)

上記の観測挙動を参考に独自実装したものです。onWatch のコードや認証処理は使用していません。公式クライアントではありません。
