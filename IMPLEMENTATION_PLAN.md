# GPTScan ESM baseline implementation plan

**目標**　在 `baseline-adaption` 以 upstream `main@29a1747` 為基準，保留 GPTScan 的判斷流程。每次實驗使用同一份 native results 產生兩組 SCAR predictions，衡量兩種 reporting 方式對評分、執行時間與 token usage 的影響。

**計量邊界**　Dataset preparation、Detection、Reporting 與 prediction assembly 屬於 baseline。**Evaluation 只產生評分、狀態與必要 artifacts，不計 execution time、token usage 或 cost。** 所有 baseline 計時器及 usage aggregation 必須在呼叫 Judge 前結束。

這是設計與驗收文件。下列 CLI、模組名稱、欄位名稱與預設失敗處理是建議的實作介面。既有 upstream 行為、已決定的實驗條件及仍待驗證的相容性分開說明。

## 1. 實驗設計

| 決策 | 規格 |
|---|---|
| 實驗單位 | 一個 run 包含 manifest 選定的 repositories。每個 repo 只有一份採用中的 native report |
| 實驗版本 | A 為 `gptscan-esm-template-v1`，B 為 `gptscan-esm-llm-v1`。每次都產生兩組，不提供 `--report-mode` |
| 共用輸入 | 兩組共用同一份 native report。B 使用與 Detection 一致的 source snapshot。Python 管理 identity、location、severity 與 metadata |
| 比較變因 | A 使用 YAML template。B 使用既有 finding 和對應 contract source 生成四個文字欄位。差異同時包含 source context 和生成方式 |
| 控制條件 | 同 repo 的 finding 數量、ID、順序、severity、locations 必須一致。兩組使用相同 Ground Truth、Judge model 及評分設定 |
| 執行順序 | Preparation → 全部 Detection 結束 → Reporting A、B → 兩組 validation → 分別 Evaluation |
| 參考範圍 | `price-manipulation` 只供了解既有行為與相容性問題。保留 upstream CLI，baseline 有獨立入口 |

```mermaid
flowchart TD
    P[Dataset preparation] --> D[Detection]
    D --> N[每個 repo 一份 native report]
    N --> A[Option A · YAML template]
    N --> B[Option B · Per-finding LLM reporting]
    S[對應的 contract source] --> B
    A --> V[PredictionCase validation 與 A/B 配對]
    B --> V
    V --> M[保存 baseline timing 與 usage，停止計量]
    M --> JA[SCAR Evaluation A]
    M --> JB[SCAR Evaluation B]
    G[Ground Truth] --> JA
    G --> JB
```

若某個階段失敗，保留已產生的有效資料及診斷。缺少結果時不可將失敗解讀成零 findings，也不可無聲縮小實驗集合。

## 2. Dataset preparation

### 2.1 資料來源

所有路徑相對於 `--scar-dir`。Dataset 使用指定 working copy 的檔案。OAuth provider、Evaluator 和預設 Ground Truth 使用第 8 節的 pinned revision。

| 來源 | 用途與限制 |
|---|---|
| `dataset/scar/ground_truth_targets.json` | 唯一 repo selection 來源。從 `repos[]` 只取 `repo_id` 與 `repo_root`，忽略 `target_contracts`、target functions 和其他答案資訊 |
| `candidate-repos/…` | 依 manifest 的 `repo_root` 定位 source。所有對外位置都轉成 repo-relative POSIX path |
| `dataset/repos/<repo_id>/build.json` | 讀取 pinned ref 及 `analysis_input.path`，定位既有 Crytic Compile archive |
| `analysis_artifacts/*_export_archive.json` 與對應 `.manifest.json` | 和 PMDetector 共用的 SCAR compilation artifacts，保留 dependencies、source inventory 與 build provenance |
| `dataset/repos/<repo_id>/audit_scope.json` | `include_paths` 定義 candidate target 的範圍 |
| `dataset/downstream-stage1/pilot-v1/ground_truth/` | 只供 Evaluation 使用。可以記錄評估資料的 hashes，不將 labels 或 Ground Truth 文字送進 Detection 或 Reporting |

本次規劃時的 snapshot 有 **23 個選定 repos、23 組 archive 與 scope、48 筆對應的 gold_verified findings**。PMDetector 的 `848068c-5/discovery.json` 指向相同的 23 組路徑。整個 pilot-v1 多出的 `margintrading` 未列於 manifest。這些數量只作為本次 snapshot 的驗收參考，程式不得硬編碼。舊實驗的 42 筆 Ground Truth 不沿用。

### 2.2 Preparation contract

每個 repo 產生一個 `DatasetJob`，包含 repo identity、source root、archive 與 manifest 路徑、scope、source inventory、input hashes。執行中可使用 absolute paths，輸出位置必須可攜。

1. 驗證 manifest 非空、數量一致、repo ID 唯一、root 在預期目錄內。指定 `--repo-id` 時取有效子集，未知 ID 報錯。依 repo ID 固定順序。
2. 使用既有 SCAR archive 的驗證規格，核對 repo ID、source ref、archive digest、build recipe、compiler 設定和 source inventory。驗證不可只靠檔名。原始 archive 唯讀，GPTScan 不負責另一套 build pipeline。
3. 將 compilation context 和 source snapshot 視為同一版本的兩種表示。保留原始檔案結構與行號，不 flatten。比對來源路徑及內容 hash，遇到衝突、缺檔、越界或對應不唯一時保存錯誤。
4. 驗證 scope。明列 file 依 exact match，以 `/` 結尾的 directory 遞迴比對，均相對於 `repo_root`。沿用 SmartAuditFlow 對 production sources、明列 file、test/script suffix、symlink 的處理語意。缺少或無效 scope、沒有 eligible source 均視為 preparation failure，不退回全 repo。
5. 每個 repo 記錄 `preparation_seconds` 與驗證狀態。區分「沒有 eligible source」與「有 eligible source，但沒有任何 candidate」兩種狀態。

**待驗證事項**　目前已核對 archive 路徑、SHA-256 與 pinned ref。Baseline runner 使用 pinned v2 validator 核對 build recipe。Falcon 對所有選定 archives 的相容性仍須逐一驗證。PMDetector 的 Slither 載入成功不能證明 Falcon 也能載入。不可將載入失敗記為成功或靜默降級。

## 3. Detection 的研究範圍與交付契約

### 3.1 與 upstream 的關係

保留 upstream 的 parsing、CallGraph、rule-based filtering、scenario matching、property matching、rule-defined argument extraction、static confirmation、merge 與 deduplication 語意。原始程式入口見 [tasks.py](src/tasks.py)、[analyze_pipeline.py](src/analyze_pipeline.py) 及 [utils.py](src/utils.py)。

- **Audit scope 只套用一次**，位置在 rule-based filtering 之後、LLM reasoning 之前。它只限制 candidate function。caller context、後續 reasoning、static analysis 和 reporting 不再套用 scope。scope 外 caller 因此可能出現在 context 與輸出中。
- Runner 固定選取下列七份 upstream YAML，保留其餘檔案。只新增 reporting 所需的 `output.impact`。記錄順序及各檔案 hash。
- 保留 upstream system message 和分階段 response contracts。ESM 採用下方共同研究定義，取代歷史 `PRICE_SCOPE`。不引入 SmartAuditFlow 最後一段要求完整報告的指令，不在 Option B 重複套用 ESM。
- 將 CallGraph、overload identity、checker 或 deduplication 語意的變更視為獨立研究變因，不能默認為 archive adaptation。遇到無法確定的 identity 時記錄原因。

| YAML | Upstream ID |
|---|---|
| `FirstDeposit.yml` | `first-deposit` |
| `Flashloan_Buy.yml` | `insecure-buying-behavior` |
| `Flashloan_Price.yml` | `price-manipulation` |
| `Flashloan_Vote.yml` | `insecure-vote-calculation` |
| `FrontRun.yml` | `front-running` |
| `WrongOrder_Checkpoint.yml` | `wrong-order-checkpoint` |
| `WrongOrder_Interest.yml` | `wrong-order-interest` |

已確認的共用 ESM 定義原文如下，保留原有文字與換行。

```text
**Audit ONLY for Economic State Manipulation Vulnerabilities in financially
sensitive smart-contract logic.**

- Economic state as protocol-level values and relationships whose integrity
  affects an operation's economic outcome.
  - ex: oracle and market prices, accounting-derived exchange rates and
    valuations, AMM balances and reserves, LP-related states
- ESM vulnerability exists when an adversary can induce or exploit a violation
  of an operation's economic-integrity requirements, yet the operation commits
  an economically relevant state transition. The outcome differs materially
  from an integrity-preserving execution of the same intended operation under
  equivalent external condition.
```

### 3.2 Native report

每個 repo 在 merge、deduplication 完成後保存一次 `native_report.json`。保留 upstream 的 `results[]`、`code`、`severity`、`title`、`description`、`recommendation` 及 `affectedFiles[].range`。保留原本組裝報告時已知的 contract、function 與 source identity，避免後續靠 line numbers 猜測名稱。Baseline native report 內建 `repo_id`、`archive_sha256`、repo-relative path、contract、function 和各位置的 `source_sha256`。

保存 report hash、結果順序及 source snapshot reference。兩條 reporting 路徑只讀同一份結果。每個 finding 使用固定的內部 key，例如 native report hash 加原始 index，避免並行完成順序改變配對。SCAR 的 `finding_id` 由 Python 最終組裝時產生，例如 `GPTSCAN-0001`，同一份 native report 的兩組 ID 必須一致。

## 4. Reporting 與 PredictionCase

### 4.1 Option A 與 Option B

| 欄位 | A · Template | B · Source-grounded LLM |
|---|---|---|
| `title` | native `title` | LLM |
| `description` | native `description` | LLM |
| `impact` | 依 rule ID 取得 YAML `output.impact` | LLM |
| `mitigation` | native `recommendation` | LLM |
| `severity` | 沿用 native 值 | 同 A |
| `vulnerable_code` | Python 轉換所有 `affectedFiles` | 同 A |
| `finding_id`、`repo_id`、`detector_metadata` | Python | Python，僅 variant version 不同 |

A 不呼叫 LLM。七條 YAML 的 impact 使用條件式敘述，不能將可能後果寫成已確認的損失。

B 每筆既有 finding 獨立產生一份報告。僅傳入 native `title`、`description`、`recommendation`、`affectedFiles`，另附 affectedFiles 指向的完整 contract source，保留 file、contract 和原始行號。依 source identity 去重，同一個 finding 可以有多個 contracts。使用同一份 snapshot，不額外延伸其他 source。不可傳送 ID、severity、metadata、A 的 impact、Ground Truth、其他 detector 的報告或憑證。

B 只改寫既有 finding 的四個文字欄位。不可增刪、合併、拆分或重新判定 finding，不可加入 source 與原始報告無法支持的事實。以 strict JSON Schema 限定單一 object、四個必填非空字串、拒絕額外欄位。LLM 不需知道或回傳 `finding_id`。

```json
{
  "title": "Finding title",
  "description": "Description grounded in the supplied report and source.",
  "impact": "Potential consequences.",
  "mitigation": "Recommended change."
}
```

若 source 無法唯一解析、超出可用 context、stream 不完整或輸出不合法，保存該筆錯誤與可用 trace，B 標為 incomplete。不可默默截斷、丟棄 finding 或以 A 冒充 B。若成功完成 Detection 且零 findings，兩組皆寫入 `predictions: []`，B 不送 request。

### 4.2 最終 schema 與驗證

每個 variant 在自己的 `predictions/<repo_id>.json` 輸出 SCAR `PredictionCase`。以下為 A 的結構示意。

```json
{
  "repo_id": "example-repo",
  "detector_metadata": {
    "detector_version": "gptscan-esm-template-v1",
    "llm_model": "gpt-5.6-luna"
  },
  "predictions": [
    {
      "finding_id": "GPTSCAN-0001",
      "title": "Example finding",
      "severity": "HIGH",
      "description": "Example description.",
      "impact": "Potential impact.",
      "mitigation": "Recommended change.",
      "vulnerable_code": [
        {
          "file": "contracts/Example.sol",
          "contract": "Example",
          "function": "example",
          "start_line": 20,
          "end_line": 45
        }
      ]
    }
  ]
}
```

- 同一 variant 全目錄的 detector metadata 一致。採用 SCAR legacy mode，全數省略 `verdict` 與 `poc`。
- `file` 為 repo-relative POSIX path，`contract`、`function` 不得為空。行號為 1-based inclusive，兩者同時為 null 或滿足 `1 ≤ start_line ≤ end_line` 且不超出檔案。不可使用 `lines`。
- 以 pinned SCAR model 驗證單檔，另驗證 repo 集合、檔名及 repo 內 ID 唯一性。逐 repo 比對 A/B 的數量、順序、ID、severity、locations 與 native report hash。配對失敗時保留診斷，暫停正式比較。

## 5. Runner 與 concurrency

### 5.1 Runner interface

建議單一入口 `python -m src.baseline.runner`，另提供同一個 `run(...)` Python API。從 repo root 執行。新 run 從 SCAR archive 啟動 Detection，recovery 從同一 run 的 checkpoint 繼續。Upstream CLI 仍有獨立入口。

| Argument | 預設或用途 |
|---|---|
| `--scar-dir` | 必填，指定 SCAR working copy |
| `--output-dir` | 必填，新 run 使用尚未存在的目錄，recovery 指定原目錄 |
| `--repo-id` | 可重複指定，run 省略時選取全部 manifest repos，recovery 時只指定待恢復的 repos |
| `--mode` | `run` 或 `recovery`，預設 `run` |
| `--model` | Detection 與 B 共用，預設 `gpt-5.6-luna` |
| `--judge-model` | 可獨立指定，預設 `gpt-5.6-luna` |
| `--oauth-credential-file` | Optional，由 SCAR provider 負責解析與更新 credential |

Concurrency defaults 集中定義並寫入 provenance。Detection 記錄 `detection_repo_concurrency`、`detection_function_concurrency`、`detection_request_concurrency`，Reporting 記錄 `reporting_repo_concurrency` 和 `reporting_finding_concurrency`。第一版不需要獨立的 global limit CLI，也不提供關閉任一 reporting variant 的選項。

### 5.2 Phase 邊界與資源上限

| Phase | 討論採用的 concurrency 上限 | 最大 in-flight LLM requests |
|---|---|---:|
| Detection | 2 repos × 每 repo 3 functions × 每 function 2 requests | 12 |
| Template reporting | 純 Python | 0 |
| LLM reporting | 4 repos × 每 repo 3 findings | 12 |
| Evaluation | SCAR Judge 使用 4，兩組依序執行 | 4 |

這些數字是實驗預算上限，不代表實際同時執行量或 provider 保證的 capacity。內部 LLM transport 的全域上限為 12。Detection 與 Reporting 使用 phase barrier，不相互重疊。A 可以在 B 執行期間完成。全部 predictions 完成驗證並結束 baseline 計量後才能呼叫 Judge。

- 必須維持原有資料依賴，不能為達到 concurrency 數字改變判斷順序。輸出順序依原始 index，與 request 完成時間無關。
- 各 repo 的暫存檔與可變狀態須隔離。特別驗證 upstream 固定名稱的 `callgraph.json`、全域 token counters、multiprocessing timeout 不會污染其他 repo。
- 以 synthetic jobs 驗證 concurrency 上限、取消時資源釋放、trace 完整性與 deterministic ordering。Baseline 目前每個 function 的相依 requests 依序發送，實際上限為 1 並寫入 provenance。

## 6. OpenAI Direct OAuth 與 trace

### 6.1 Transport contract

沿用 SmartAuditFlow 的 provider 分工。使用 pinned SCAR `src/openai_auth` 的 `OpenAIClientProvider` 處理 credential resolution、refresh 與 SDK client 管理。Detector 及 B 使用同一組 model、auth policy 和 trace 欄位。Judge 由 SCAR 自有的 OAuth 路徑處理，不經 baseline 計量。

- SmartAuditFlow 參考版本使用 `openai==2.28.0` 和 Pydantic v2，upstream GPTScan 使用 `openai==0.27.8`。規劃獨立 `requirements-baseline.txt` 與相容性測試，避免新入口在 import 時載入舊版 SDK 專用介面。保留原始 requirements。
- 使用 Responses API，`stream=True`、`store=False`，SDK `max_retries=0`，沿用 SDK timeout policy 並記錄版本。SDK read timeout 和 request 總時間不同。確認 upstream timeout wrapper 不會造成雙重逾時或遺失紀錄。
- Provider/client 初始化及 credential refresh 需同步。credential 不寫入 provenance、trace、log、錯誤訊息或 output artifacts。不得自動切換 model 或 auth mode。
- 完整收到 `response.completed`、成功狀態與非空內容才接受。failed、incomplete、stream 中斷或空白回應均記錄錯誤。部分文字只作診斷，不作有效結果。只有 B 使用四欄 strict JSON Schema。
- 對齊 SmartAuditFlow 的 terminal error 行為。OAuth credential error、quota 或 provider 明確的 usage/rate limit terminal error 會保留第一個原因並阻止新 requests。已送出的 requests 完成後照常保存。未送出者記為 `request_sent=false`，不計 LLM calls。一般錯誤限制在對應的工作單位，交給 recovery，不無限重試。

### 6.2 Trace contract

每一筆 request 關聯 repo、phase、stage、工作單位、原始 index 與 attempt。依 stage、request、repo、phase 邊界保存，使用 atomic replace 或等效可恢復的 checkpoint。避免多個 workers 互相覆寫。錯誤只保留經整理的類別與訊息，不保存 headers、完整 prompt、raw stream 或整個 source bundle。模型原始回覆可能引述 source，仍需視為實驗資料。

| 層級 | 主要欄位 |
|---|---|
| Request | `request_sent`、`status`、`model`、`response_id`、`response`、`error`、`request_duration_seconds`、`queue_wait_seconds`、`usage`、`telemetry` |
| Stage | `status`、`duration_seconds`、依原始順序排列的 request records、失敗與跳過原因 |
| Repo / phase | `execution_summary`、`total_execution_time`、`total_llm_calls`、`model_failures`、候選與 native findings 數量、usage coverage |

Telemetry 欄位對齊 SmartAuditFlow 的 `first_byte_seconds`、`first_text_seconds`、`last_byte_seconds`、`idle_duration_seconds`、`sse_event_counts`、`byte_timing_available`。沒有 HTTP body timing 時，相關時間為 null，不用 SSE event 推算。只記時間及 counters，不逐 chunk 寫檔。

## 7. Timing 與 token accounting

### 7.1 Execution time

使用 monotonic clock。Request duration 從進入 adapter 到完成或失敗，包含排隊與 client initialization。另記 queue wait。Streaming telemetry 在即將送出 provider request 時開始，不包含上述等待。Stage 與 phase 計時使用各自的實際起訖時間。

| 每 repo 欄位 | 起訖與用途 |
|---|---|
| `preparation_seconds` | Repo input resolution、archive 與 scope 檢查、snapshot preparation |
| `detection_seconds` | Repo 開始處理至 native report 寫入完成 |
| `template_reporting_seconds` | A mapping、assembly、單組 validation 到 prediction 寫入完成 |
| `llm_reporting_seconds` | B source 準備、各 finding requests、assembly、單組 validation 到 prediction 寫入完成 |
| `template_detector_seconds` | preparation + detection + template reporting |
| `llm_detector_seconds` | preparation + detection + LLM reporting |
| `cumulative_request_seconds` | 實際送出 requests 的 duration 總和，僅作診斷 |

兩個 detector 指標是每 repo 各 variant 的分段實測時間總和，排除等待其他 repo 通過 phase barrier 的空檔。用於與 SmartAuditFlow `detector_seconds` 比較。每個 phase 及整個 baseline 的 `wall_clock_seconds` 則獨立實測，包含該範圍內的排程與等待，不加總並行工作。整體 baseline 從 preparation 開始，到兩組 predictions 完成配對驗證為止。不要以整個 CLI process 的起訖時間替代。

### 7.2 Token usage 與成本口徑

以 provider response 的 `usage` 為準，沿用 SmartAuditFlow 既有欄位及 null 語意。

| 欄位 | 說明 |
|---|---|
| `input_tokens`、`output_tokens`、`total_tokens` | 分別保存 provider 提供的值 |
| `input_tokens_details` | `cached_tokens`、`cache_write_tokens`，有提供時保留 `cache_write_tokens_details` 的 TTL breakdown |
| `output_tokens_details` | `reasoning_tokens` |
| Coverage | `llm_calls`、`failed_calls`、`requests_with_usage`、`requests_without_usage`，必要時標示個別欄位缺值 |

- 依 request → stage → repo → phase → run 彙總。保留 failed requests 已回傳的 usage，未送出者不列入。缺失欄位保留 null，部分已知時呈現 known subtotal 和 coverage，不能標示為完整總量。
- Cached tokens 已包含在 input，reasoning tokens 已包含在 output，不重複加總。使用 token usage 表示 inference 消耗，不套用 upstream 歷史 API 價格或假設 OAuth 的美元費率。
- A 的比較用量為 Detection。B 為 Detection 加 B reporting。實際 run 只計共用 Detection 一次，再加實際發出的 B requests。A 的 reporting 為已知零 calls。
- 分開呈現 `active_result_usage` 與 `total_consumed_usage`。前者追溯到最終採用的資料，後者涵蓋所有 attempts，包括失敗與 recovery。保留原始 request records，依唯一 attempt/request key 防止重複加總。

**Evaluation 排除規則**　不建立 `evaluation_seconds`、Judge usage/cost summary、Judge request trace 或含 Judge 的 run duration。評估失敗與重跑也不新增任何 baseline 計量。Pinned SCAR 的原生 Judge artifact 可能保留 provider 回傳的 `usage`，照原樣保存，runner 不讀取或彙總該欄位。

## 8. SCAR Evaluation

SmartAuditFlow 參考 pin 為 `98d914a8474ad45db86928ae96710882dfe8d3c0`。以此 Git object 取得 OAuth provider、`src/benchmark_eval` 與預設 Ground Truth，隔離 GPTScan 與 SCAR 同名的 `src` package。記錄 revision、實際 Ground Truth hashes 與 Judge configuration。已確認該 pin 和 working copy 在選定 23 個 repos 的 48 個 gold finding IDs 一致。ID 一致不能取代內容 hash 驗證。

| 設定 | 值 |
|---|---|
| Auth / weight profile | OAuth / `end-to-end-v2` |
| Batch size / max concurrency | 10 / 4 |
| Temperature / deduplication threshold | 0 / 0.8 |
| Input | A、B 分別讀取獨立的 `predictions/`，明確核對選定 repo 集合 |
| Output | 各自的 `evaluation/<variant>/<session_id>/`、manifest、Judge artifacts、`report.json`、`report.md` |

兩組使用相同選取集合與 Judge configuration。檢查每組 report 存在且合法。以 variant 保存評分、完成狀態、錯誤類別、artifact 路徑及輸入 hash。單組 Judge 失敗可單獨恢復，另一組結果維持有效。不得為了完成 evaluation，自動排除失敗 repo 或改寫 predictions。

## 9. Artifact layout 與 recovery

```text
baseline-output/<run_id>/
├── .lock
├── provenance.json
├── run_status.json
├── run_summary.json
├── prompts/<sha256>.txt
├── sessions/<session_id>/
│   ├── session.json
│   ├── detection/<repo_id>/
│   │   ├── native_report.json
│   │   └── trace.jsonl
│   └── reporting/
│       ├── template/predictions/<repo_id>.json
│       └── llm/
│           ├── predictions/<repo_id>.json
│           └── traces/<repo_id>.jsonl
└── evaluation/<variant>/<session_id>/
    ├── manifest.json
    ├── judge_artifact.json
    ├── report.json
    └── report.md
```

| 檔案 | 責任 |
|---|---|
| `provenance.json` | Git HEAD、實際 source hashes、SCAR pin、repo selection、archive/scope/source hashes、rules 與 prompt 版本、models、auth mode、timeout、concurrency、Judge 設定 |
| `run_status.json` | 每個 repo 及 phase 的狀態、採用的 session、產物路徑、hashes、錯誤與待恢復項目 |
| `run_summary.json` | 各 repo 與全體 baseline 計量、A/B 比較、coverage、有效與實際消耗 |
| `sessions/<session_id>/session.json` | 初跑或 recovery 的指定範圍、Preparation 結果、實際工作及 Evaluation 狀態 |
| `detection/<repo_id>/trace.jsonl` | 同一 session 的 candidate selection、LLM requests、解析結果、static confirmation 和 finding IDs |
| `prompts/<sha256>.txt` | 啟用 `--save-prompts` 時保存按內容去重的 Detection prompt 和 instructions |

### 9.1 狀態語意

| 狀態 | 行為 |
|---|---|
| `completed` | 必要輸入與輸出完整、通過 validation。零 findings 也是有效結果 |
| `completed_with_errors` | 有合法輸出但存在局部分析錯誤。保留並揭露不完整性，不與完整結果混為一談 |
| `failed` / `timed_out` / `schema_failed` | 保存錯誤與 trace，禁止以空 predictions 或其他版本替代 |
| `needs_recovery` | 尚缺必要結果、配對失敗或 Judge 未完成，保留可重用成果 |

建議預設只在選定集合都有可配對的合法結果後進行正式 Evaluation。若有 `completed_with_errors`，明列受影響 repos 與原因，保留「程序完成」和「分析完整」兩個獨立狀態。B 缺失任何一筆 native finding 均屬未完成，不將剩餘 findings 當作完整結果。

### 9.2 Recovery 的最小重跑範圍

| 失敗點 | 恢復方式 | 必須重新驗證 |
|---|---|---|
| Preparation / Detection | 只恢復受影響 repo，其他 repo 沿用通過 hash 驗證的結果 | 若 native report 改變，對應 A、B 與舊 Judge 結果失效 |
| A mapping | 從原本 native report 重建 A | A schema、A/B 配對、A 的 Judge |
| B 單一 finding | 以原始 index 對應新的 attempt，沿用相同輸入的成功項目 | B 完整性、A/B 配對、B 的 Judge |
| Judge | 只重跑失敗的 variant evaluation | Prediction hashes、Ground Truth hashes、Judge 設定、report 完整性 |

Recovery 仍使用原 run 的 repo 集合。鎖定同一 output directory，先驗證輸入與設定，再將新產物寫到新 session。SCAR Judge 的暫存 predictions 取自各 session 通過驗證的產物。驗證成功後更新 active 路徑，舊版本留在產生它的 session。若 model、scope、source、rules 或 prompt 發生實驗性變更，建立新 run。每個新 run 從 SCAR archive 開始，native results 只在同一個 run 的 recovery 重用。

## 10. 模組分工與實作順序

以下按依賴關係排列。保持單一 runner 與薄介面，實際模組可依既有專案結構合併。

| 順序 | 建議位置 | 可驗收交付物 |
|---|---|---|
| 1 | `src/baseline/config.py`、`dataset.py` | 明確的設定與 DatasetJob、manifest 選取、scope 與 integrity 檢查、compatibility 紀錄 |
| 2 | `src/baseline/prediction.py`、`reporting.py` | 以 synthetic native results 驗證 A/B 欄位、source identity、配對及 pinned schema validation |
| 3 | `src/baseline/oauth.py`、`trace.py`、`telemetry.py` | 以 fake provider 驗證 transport contract、stream lifecycle、timeout、usage、terminal errors 與隱私 |
| 4 | Upstream boundary 與 `src/baseline/runner.py` | 第 3 節的 native report contract、phase barrier、資源隔離、固定順序與 atomic checkpoint |
| 5 | `src/baseline/runner.py` 與 SCAR adapter | 跨 phase recovery、variant validation、兩份 evaluation reports 與計量邊界 |
| 6 | `tests/`、`BASELINE.md`、`requirements-baseline.txt` | 各模組 regression tests、離線整合測試、使用與重現說明、已知限制 |

## 11. 驗收清單

先用 synthetic fixtures、mock responses、fake clock 和 stub Judge 驗證，不需要登入、付費請求或實際掃描。

- [ ] **Dataset**　選取與 manifest 一致，未知／重複 ID、錯誤 hash、scope 缺漏及 path 越界均有明確診斷。相同 repo 清單下改變 target labels 不會改變 detector inputs。
- [ ] **Scope**　候選範圍只套用一次。以 synthetic caller/callee 檢查 scope 外 context 不被後續階段再次排除。七份 YAML 與共同定義有穩定 snapshot。
- [ ] **Reporting**　同一 native report 只讀取一組 detection 結果，兩組 ID、順序與 locations 相同。重複 contract 只出現一次，B 的 payload 不含 ID 或 A 的 impact。零 findings 無 LLM request。
- [ ] **Validation**　缺欄位、錯誤行號、不唯一位置、重複 ID、B 多出或缺少 finding 均有測試。多個 contracts 與合法 null 行號可通過。
- [ ] **Concurrency**　以受控的 mock jobs 驗證各層上限、phase 無重疊、完成順序打亂時輸出仍穩定。兩個 repo 的相同檔名不互相覆寫。
- [ ] **OAuth**　驗證 completed、incomplete、missing usage、partial stream、provider error、credential refresh 失敗及未送出 request 的區別。檢查 artifacts 不含測試 credential。
- [ ] **Timing**　三個同時開始、分別耗時 12、8、15 秒的 mock calls，request 累積為 35 秒，該段 wall time 為 15 秒。另驗證排隊時間與 stream telemetry 的起算差異。
- [ ] **Usage**　Detection 使用 100 tokens、B 使用 30 時，A 比較值 100、B 比較值 130，當次實際消耗 130。另測失敗重跑、cached/reasoning details 及 null usage 未誤計。
- [ ] **Evaluation 隔離**　令 stub Judge 產生任意延遲與模擬 usage，分別測試成功、失敗、重跑。所有 baseline time、usage、cost 欄位保持一致，runner 不新增任何 Evaluation 計量。
- [ ] **Recovery**　模擬 B 單筆失敗、Judge 單組失敗、staging 中斷、input hash 改變。可沿用的成功結果不重做，不混用前後版本。
- [ ] **完整性**　每個 selected repo 都有兩份有效 PredictionCase 或明確記錄的失敗原因。正式完成須有兩組配對成功的 predictions、兩份 Judge reports、完整 provenance 與 summary。

## 12. 參考實作

- SmartAuditFlow worktree 下的 `smart-contract-audit/BASELINE.md`、`src/baseline/runner/_dataset.py`、`runner/_scar.py`、`oauth.py`、`trace.py`、`telemetry.py` 和 `src/workflow/nodes.py`。
- PMDetector 的 `pmdetector/dataset_adapter.py`，對照 dataset discovery、audit scope、source inventory、prediction assembly。PMDetector 的 static cache 不列為 GPTScan dependency。
- SCAR 的 `scripts/docker_repo_runner.py`、`src/openai_auth`、`src/benchmark_eval/contract.py`、`validation.py` 和 `judge_runner.py`。版本以第 8 節為準，archive 規格依實際 dataset manifest 另記。
