# GPTScan baseline

Baseline runner 從 SCAR archive 執行 GPTScan Detection，每個 repo 保存一份 native report，再產出 Option A、Option B 和各自的 SCAR Evaluation。兩組預測共用 finding ID、位置、severity 和原始順序。實驗規格見 [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md)。

## 安裝

從 GPTScan repository root 執行。Baseline 使用 Python 3.12、Git 和支援 `fcntl.flock` 的 macOS 或 Linux。Detection 會從 `PATH` 呼叫 `java` 來建立 Solidity CallGraph。請使用已通過 CallGraph smoke test 的 Java 21。

macOS 若使用 Homebrew，安裝 Eclipse Temurin 21 的預編譯套件，並在執行 runner 的同一個 terminal 設定 `PATH`。Temurin cask 有支援 macOS 14 的安裝套件，可直接安裝。 [Homebrew Temurin 21](https://formulae.brew.sh/cask/temurin@21)

```bash
brew install --cask temurin@21
export JAVA_HOME="$(/usr/libexec/java_home -v 21)"
export PATH="$JAVA_HOME/bin:$PATH"
```

Linux 可用系統 package manager 安裝 OpenJDK 21。若已安裝 Java 21，確認執行 runner 的 terminal 可以找到它。

```bash
java -version
```

確認指令成功且顯示 `21` 後，再安裝 Python 依賴。`pytest` 使用測試替身模擬 CallGraph 或 Detection，因此測試通過後仍須用 `java -version` 確認本機的 Java 環境。

```bash
python3.12 -m venv .venv-baseline
.venv-baseline/bin/python -m pip install -r requirements-baseline.txt pytest
```

Slither 隨 baseline 依賴安裝。若要使用 Falcon backend、執行舊版 CLI 或比對兩個 backend，再安裝固定版本的 Falcon。其套件 metadata 指定舊版 OpenAI SDK，因此用 `--no-deps` 安裝。

```bash
.venv-baseline/bin/python -m pip install --no-deps \
  'falcon-analyzer @ git+https://github.com/MetaTrustLabs/falcon-metatrust.git@93c1be7914f24e5567ff17da45be6f87b506c069'
```

## 執行

`--scar-dir` 指向含有 dataset 的 SCAR checkout。Repo selection 取自 `dataset/scar/ground_truth_targets.json` 的 `repo_id` 和 `repo_root`。每個選定 repo 都需要 `build.json`、audit scope、Crytic Compile archive 和對應的 v2 manifest。Checkout 須包含以下 Git objects。

| Revision | 用途 |
| --- | --- |
| `98d914a8474ad45db86928ae96710882dfe8d3c0` | OAuth、PredictionCase、Judge 和 pilot-v1 Ground Truth |
| `7cca0285894f69e443742bc5c19023b15dc46d82` | v2 archive validator |

```bash
.venv-baseline/bin/python -m src.baseline.runner \
  --scar-dir /path/to/SCAR \
  --output-dir baseline-output/run-001 \
  --repo-id example
```

新 run 使用未建立的 output directory。可重複指定 `--repo-id`，省略時執行全部選定 repos。`--model` 由 Detection 和 B 共用，`--judge-model` 獨立設定，兩者預設皆為 `gpt-5.6-luna`。OAuth credential 由 SCAR provider 管理，可用 `--oauth-credential-file` 指定。Detection 和 B 會將必要的 source context 送給 provider，SCAR Judge 會送出評分所需資料。請使用獲准傳送的 source。

新 run 預設使用 Slither。可用 `--static-backend falcon` 選擇 Falcon。`provenance.json` 記錄所選 backend 和版本，recovery 沿用原 run 的 backend。切換 backend 時需建立新 run。

1. **Preparation** 驗證 SCAR archive、source hashes 和 audit scope。
2. **Detection** 使用同一份 archive 的 compilation context 和 source snapshot 執行上游 GPTScan，依 audit scope 選擇 candidate functions。每個 repo 寫入一份含 repo-relative path、contract、function、行號及 source SHA-256 的 native report。Backend 載入錯誤與局部分析失敗可在狀態及 trace 中查閱。
3. **Reporting** 等待 Detection 階段結束。Option A 使用原始 template 文字與 YAML impact。Option B 使用同一筆 finding 和對應 contract source 改寫四個文字欄位，最多並行 4 個 repos、每個 repo 3 筆 findings。零 findings 會為兩組寫出空 predictions。
4. **Evaluation** 在選定 repos 的兩組 predictions 通過配對和 schema 驗證後，各跑一次 SCAR Judge。

Detection 最多並行 2 個 repos，每個 repo 最多 3 個 candidate functions。單一 function 的 LLM requests 依資料相依順序執行，static confirmation 在該 repo 內依序處理。

Slither 以 strict mode 載入 archive。若同名 contract 造成解析失敗，runner 會在記憶體中依 compiler declaration ID 區分名稱。若之後只卡在 production import closure 以外的 test 或 script，就排除這些檔案的 AST 和 CallGraph 輸入。完整 audit scope 及其 imports 仍會保留。這兩項調整會寫入 Detection trace 的 `archive_compatibility` 事件，原始 archive 和 source bytes 維持原樣。

若 CallGraph 沒有指向 overloaded function 的 name-only caller edge，Slither backend 會以原始檔案和宣告位置分開分析每個 overload。有 caller edge 而無法判定指向哪個 overload 時，runner 仍會回報 ambiguity。

全量執行時，沿用 baseline runner 並省略 `--repo-id`。

```bash
.venv-baseline/bin/python -m src.baseline.runner \
  --scar-dir /path/to/SCAR \
  --output-dir baseline-output/run-all-001
```

Runner 在 stderr 顯示各階段的進度和失敗摘要。互動式 terminal 會原地更新目前階段的進度，非互動式輸出每個階段只留一行。最後的 `completed` 或 `needs_recovery` 仍由 stdout 輸出。詳細的 repo 狀態和 checker 參數可從 `run_status.json` 與 Detection trace 查閱。

## 結果與 recovery

| Artifact | 內容 |
| --- | --- |
| `provenance.json` | 輸入、版本、archive、scope、rules、prompt 與執行設定 |
| `sessions/<session_id>/session.json` | 初跑或 recovery 的 repo 選取、Preparation 結果、各階段工作範圍和狀態 |
| `sessions/<session_id>/detection/<repo_id>/` | Native report 和 Detection 的 `trace.jsonl`。部分分析失敗時可留下 `partial_native_report.json` |
| `sessions/<session_id>/reporting/<variant>/predictions/` | Option A（`template`）和 Option B（`llm`）交給 SCAR 的 cases |
| `sessions/<session_id>/reporting/llm/traces/<repo_id>.jsonl` | Option B 本次 session 的改寫 requests、回覆、usage 和 telemetry |
| `evaluation/<variant>/<session_id>/` | SCAR 原生 manifest、Judge artifact 和報告 |
| `run_status.json` | Repo 和 Evaluation 狀態，以及目前採用的產物路徑和 hashes |
| `run_summary.json` | Baseline wall time、phase time、token usage 和 coverage |

Detection trace 用 `candidate_id`、`candidate_seq`、`context_id` 串起 candidate、scenario、property、arguments、static confirmation 和 finding。Request 事件保存原始回覆與 usage，decision 事件保存解析結果與下一步。並行執行的事件可用 candidate ID 讀取。

```bash
trace="baseline-output/run-001/sessions/initial/detection/<repo-id>/trace.jsonl"
jq 'select(.event == "finish") |
    {status, candidate_functions, native_findings, detection_seconds,
     llm_calls: .execution_summary.llm_calls}' "$trace"
jq -c 'select(.candidate_id == "<candidate-id>") |
    {candidate_seq, context_id, event, stage, rule_id, outcome, checker, result}' "$trace"
```

先用 `finish` 確認 Detection 是否完成，以及實際有多少 findings，再沿 candidate 查它停在哪個 stage。`request.status: "completed"` 表示收到 LLM 回覆；`static_confirmation` 的 `outcome: "rejected"` 表示該 rule 未通過 confirmation。要追查輸入，對照 `scenario` 的 `questions` 與 `parsed`、`arguments` 的 `parsed`、`filtered` 和 `checker_args`。

有效 JSON 的參數若未通過 rule 的描述或變數篩選，會記為 `arguments` 的 `rejected`。無法解析的參數 JSON 最多會向模型再請求兩次，連續失敗仍記為 Detection error。每次請求都會保留在 trace 和 usage 統計。

Trace 預設保存 source 參照與 prompt hash。加上 `--save-prompts` 會在該次執行把完整 Detection prompt 和 instructions 寫入 `prompts/<sha256>.txt`。相同文字共用一份檔案。

`active_result_usage` 計入最終採用的 Detection 和 B 結果。`total_consumed_usage` 計入本次 run 的 Detection 與 Reporting 已送出 requests，包含失敗與 recovery。一次共用 Detection 在實際消耗只算一次。Provider 欄位缺值時搭配 coverage 解讀 known subtotal。Evaluation 在 baseline 計量停止後執行。

若顯示 `needs_recovery`，使用同一個 output directory 和相同實驗設定，加上 `--mode recovery`。可用 `--repo-id` 指定要恢復的 repos。Recovery 使用同一 run 內通過驗證的成功產物，並將新產物寫進新的 session。SCAR Judge 用暫存目錄讀取原 run 全部 repo 的有效 predictions。若只有一組 Judge 需要重跑，另一組可沿用原本的報告。中斷時已落盤並通過驗證的完整 request 記錄可供 recovery 使用。

舊版目錄用原版本 runner 恢復。更動 model、scope、source、rules 或 prompt 時，建立新 run。若 process 在 provider 收到 request 後、本機收到並保存回覆前中斷，該次 usage 可能無法還原。

## 離線驗收

單元和整合測試使用 synthetic reports、fake provider 或 mock HTTP stream。另可設定 `GPTSCAN_TEST_SCAR_DIR=/path/to/SCAR`，用完整的 v2 archives 執行 pinned validator 和空 predictions 的 SCAR Evaluation。空 predictions 無需 Judge model request。

若兩個 backend 都已安裝，可用既有 run 的 Detection trace 離線比對 Falcon 與 Slither。命令會核對 archive、trace 和每筆 prompt 的 hash，重播已保存的回覆，並比對判定、錯誤事件與 native report。

```bash
.venv-baseline/bin/python -m scripts.compare_static_backends \
  --scar-dir /path/to/SCAR \
  --run-dir baseline-output/d4617fb-1 \
  --output baseline-output/slither-parity-d4617fb-1.json
```

要另外驗證三個 checker 的正反案例，可設定 `GPTSCAN_TEST_SOLC=/path/to/solc` 後執行 `pytest tests/test_static_backends.py`。
