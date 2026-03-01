# macOS WhisperPad

macOS 上で動作する **menubar 常駐型の音声文字入力ツール**です。  
ローカルまたは自宅内で運用している **Whisper API** を使用し、  
ホットキー操作で音声入力 → 自動文字起こし → **即座に貼り付け** を行います。

この README は **`python3 mac_dictation.py` で直接起動する運用**を前提にしています。

---

## 特徴

- menubar 常駐
- グローバルホットキーで録音開始 / 停止
- 録音開始直後は一定時間待機（誤検知防止）
- 無音検出による自動停止
- 周囲ノイズに応じた**適応型の無音判定**
- Whisper API（OpenAI 互換）対応
- **自動貼り付け（Cmd+V を送出）**
- **直前入力の置換**（メニューから再録音）
- **ユーザー辞書**による置換補正
- **マイク選択 / 入力レベル表示**
- menubar から開ける**設定UI**
- 設定は JSON ファイルで管理
- ソースのまま運用可能

---

## 動作環境

- macOS（Apple Silicon / Intel）
- Python 3.9 以上
- Whisper API サーバ（Authorization ヘッダ対応）

---

## セットアップ

```bash
python3 -m pip install \
  rumps \
  sounddevice \
  soundfile \
  requests \
  numpy \
  pynput \
  pyobjc-framework-Quartz
```

※ urllib3 の SSL 警告を避ける場合：

```bash
python3 -m pip install "urllib3<2"
```

---

## 設定ファイル

設定ファイルは以下に配置します。

```
~/Library/Application Support/Dictation/config.json
```

### 設定例

```json
{
  "whisper_url": "https://api.openai.com/v1/audio/transcriptions",
  "api_key": "Bearer {YOUR_API_KEY}",
  "hotkey": "<f8>",
  "language": "ja",
  "api_timeout_sec": 30.0,
  "auto_paste": true,
  "record_grace_sec": 5.0,
  "silence_rms": 0.008,
  "silence_sec": 1.2,
  "min_record_sec": 0.8,
  "adaptive_silence": true,
  "adaptive_multiplier": 2.2,
  "input_device": "MacBook Pro Microphone",
  "user_dictionary": {
    "Open AI": "OpenAI",
    "マイク入力": "MicInput"
  }
}
```

### 主な設定項目

| key              | 説明                           |
| ---------------- | ---------------------------- |
| whisper_url      | Whisper API エンドポイント（例: OpenAI 公式の `/v1/audio/transcriptions`） |
| api_key          | `Authorization` ヘッダにそのまま入れる値（例: `Bearer {YOUR_API_KEY}`） |
| hotkey           | 録音開始 / 停止用ホットキー              |
| language         | Whisper API に渡す言語コード            |
| api_timeout_sec  | API タイムアウト秒数                    |
| auto_paste       | `true` なら即貼り付け、`false` ならクリップボードのみ |
| record_grace_sec | 録音開始直後の待機秒数                  |
| silence_rms      | 無音判定の RMS 閾値                 |
| silence_sec      | 無音継続で停止する秒数                  |
| min_record_sec   | 最低録音秒数                       |
| adaptive_silence | 周囲ノイズに合わせて無音閾値を調整するか |
| adaptive_multiplier | 周囲ノイズに掛ける倍率              |
| input_device     | 使用する入力デバイス名（`null` でシステム既定） |
| user_dictionary  | 文字起こし後に置換する辞書（JSON object） |

---

## ホットキー

既定値は `F8`（設定値は `<f8>`）です。

例:

* `<f8>`
* `<cmd>+<shift>+space`
* `<cmd>+<alt>+d`

書式:

* 小文字で記述
* `+` 区切り
* 修飾キーの順序は自由

---

## 起動

```bash
python3 mac_dictation.py
```

menubar に 🎙 アイコンが表示されます。  
終了するまでは、そのターミナルセッションを開いたままにしてください。

### menubar から使える追加操作

- `Replace Last Input`: 直前に貼り付けたテキストを再録音して差し替え
- `Select Microphone...`: 入力デバイスを番号で選択
- `Settings...`: ホットキー / 無音判定 / API タイムアウトなどを対話的に変更
- `Edit User Dictionary...`: JSON 形式でユーザー辞書を編集

---

## 必須権限

自動貼り付けとグローバルホットキーのため、
以下の権限が必要です。

* アクセシビリティ
* 入力監視（ホットキーが反応しない場合）

`python3 mac_dictation.py` で起動している場合、権限の対象は **`Terminal.app`**（または実際に起動に使ったターミナルアプリ）です。

* `F8` などのグローバルホットキーが反応しない場合は `入力監視`
* 自動貼り付けが動かない場合は `アクセシビリティ`
* 録音できない場合は `マイク`

を、起動に使ったターミナルアプリに対して許可してください。

---

## 注意事項

* 本アプリは **キー入力イベントを送出**します。
* macOS の仕様上、権限なしでの自動貼り付けは不可能です。
* Whisper API のレスポンス形式は OpenAI 互換を前提としています。
* `urllib3` と `LibreSSL` の警告が出る環境でも、通常はそのまま動作します。

---

## ライセンス

MIT License
