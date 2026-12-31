# SCV Water Services

SCV 水資源監測系統的後端服務集合：把 Raspberry Pi 上的實體感測器研究、驗證、部署到裝置上，將讀值寫入 Firestore 供 Dashboard 顯示，並提供 Prophet 時間序列預測與 digital twin（數位孿生）模擬。

![SCV Water Services 架構圖](docs/architecture.svg)

> ⚠️ **安全警告（部署前必讀）**
>
> - `deploy_service` 目前在未設定環境變數時會使用程式碼內寫死的預設 API key（已知問題 [#1](https://github.com/min20120907/SCV-Water-Services/issues/1)）。**務必**透過 `SCV_WATER_API_KEY` 設定自己的隨機金鑰，並視舊預設值為已外洩、予以輪替（rotate）；不要把任何金鑰值寫進文件或 commit。
> - `deploy_service` 與 `prophet_service` 的 CORS 目前允許任意 origin 且允許 credentials（[#2](https://github.com/min20120907/SCV-Water-Services/issues/2)）；`prophet_service` 更**沒有任何 authentication**。兩者都不應直接暴露在公開網路上，應放在受信任的內網、VPN 或 reverse proxy 之後。
> - SSH 連線使用 Paramiko `AutoAddPolicy`，會接受任意 host key（[#3](https://github.com/min20120907/SCV-Water-Services/issues/3)），存在 MITM 風險。

## 在 SCV 系統中的位置

```text
┌────────────────┐   X-API-Key    ┌──────────────────┐   SSH / SFTP   ┌─────────────────────┐
│  Dashboard     │ ─────────────▶ │  deploy_service  │ ─────────────▶ │  Raspberry Pi       │
│  (Flutter 前端) │                │  (FastAPI :8767) │                │  pi_driver/driver.py│
│                │ ─────────────▶ │  prophet_service │                │  (systemd user unit)│
│                │   readings     │  (FastAPI :8765) │                └──────────┬──────────┘
│                │ ◀───────────── │                  │                           │ 讀值 / 狀態
└───────┬────────┘                └────────┬─────────┘                           ▼
        │                                  │ schema / deploy_jobs      ┌─────────────────┐
        └──────────────────────────────────┴──────────────────────────▶│    Firestore    │
                                                                       └─────────────────┘
  digital_twin (:8105)：獨立的家戶用水物理模擬與情境規則，不依賴上述服務。
  deploy_cli.py：從命令列依序呼叫 deploy_service 的 research → deploy-draft → diagram。
```

- **Dashboard 前端**（[SCV-Water-Dashboard](https://github.com/min20120907/SCV-Water-Dashboard)）呼叫 `deploy_service` 做感測器部署與硬體檢查、呼叫 `prophet_service` 取得預測曲線，並從 Firestore 讀取即時讀值。
- **Raspberry Pi 感測器**由 `deploy_service/pi_driver/driver.py` 驅動，定期把讀值與狀態寫入 Firestore。
- **Firestore** 同時承載感測器 schema（site 文件）、`deploy_jobs/{job_id}` 部署進度文件與 Pi 的讀值。
- **Emulator**（[SCV-Water-Emulator](https://github.com/min20120907/SCV-Water-Emulator)）在沒有實體硬體時餵入示範資料；專案介紹頁見 [scv.github.io](https://github.com/min20120907/scv.github.io)。

## 元件

### `deploy_service/`（FastAPI，預設 port 8767）

Dashboard 的部署後端。所有 endpoint 都要求 `X-API-Key` header（與 `SCV_WATER_API_KEY` 比對）。主要流程分三段：

1. **Research**（`POST /pipeline/research`）：正規化感測器型號；已知型號走本地 catalog（`sensors_deploy.py` 內的 BH1750、BME280、DHT22、HC-SR04、YF-S201、MPU6050、DS18B20），未知型號則上網查 datasheet、呼叫本地 LLM 產生 driver 程式碼與欄位 schema，並分配 GPIO pin。接著透過 SSH 把 driver 上傳到 Pi 執行 `--selftest` 作為驗證閘門；custom driver 失敗時會進 LLM 修復迴圈（最多 3 次嘗試）。結果與證據寫入 `deploy_service/research_registry.json`。感測器未接上時會誠實回報 `no_device` 等錯誤，不會假造讀值。
2. **Deploy-draft**（`POST /pipeline/deploy-draft`）：把已驗證的 draft 部署成 Pi 上的 systemd user unit（`scv-water-{device_id}.service`），同步 Firebase service account（權限 0600），並把感測器 schema 註冊進 Firestore 的 site 文件。未通過 selftest 時預設拒絕部署，除非傳入 `force=true`。
3. **配線圖**（`POST /hardware/diagram`）：透過 `hardware_diagram.py` 產生 Fritzing 配線圖（PNG base64、SVG、wiring table）。此功能依賴 repo 外的 `wiring_gen/` 目錄與本機 Fritzing 執行檔（可用 `FRITZING_BIN` 指定），缺少時會回傳錯誤。

其他能力：legacy 一鍵部署（`POST /pipeline/deploy`、`POST /deploy`）、移除部署（`POST /undeploy`）、查詢 Pi 上 systemd unit 狀態與 journal（`GET /deploy/status/{device_id}`）、SSH 檢查 Pi 的感測器/USB/I2C/GPIO（`/hardware/inspect`）、區網 Pi 探索（`GET /scan`，mDNS + ARP + port scan，並以 MAC 前綴過濾）、外網 Pi 自行註冊（`POST /register`、`GET /registered`，註冊表只存在記憶體，重啟即清空）。

另外提供非同步 agent 部署：`POST /agent/deploy` 立即回傳 `job_id`，背景 thread 執行 headless OpenCode（部署規範在 `deploy_service/skills/pi-sensor-deploy.md`），進度鏡像寫入 Firestore `deploy_jobs/{job_id}`，前端可監聽該文件，或用 `GET /agent/jobs/{job_id}` 查詢（Firestore 優先、記憶體 fallback）。

SSH 連線細節：以請求指定的使用者登入（預設依 endpoint 不同為 `pi` 或 `admin`），驗證失敗時 fallback 到 `admin`；金鑰依序取請求參數、`SCV_SSH_KEY`、`~/.ssh/{id_ed25519,id_rsa,id_ecdsa}`、ssh-agent；`~/.ssh/config` 的 `ProxyCommand`（例如 cloudflared tunnel）會被採用。Pi 上每個裝置有自己的目錄（`~/scv_water_sensors/{device_id}/`，含 `driver.py` 與 `config.json`），`venv` 是指向共用 venv（`~/scv_water_sensors/venv`）的 symlink，避免每個裝置各占一份含 `firebase-admin` 的環境。

### `deploy_service/pi_driver/driver.py`

在 Raspberry Pi（目標為 Pi Zero 2 W、Python 3.13）上執行的實體感測器 driver。內建型別：`bh1750`、`bme280`、`hcsr04`、`yf_s201`、`dht22`，以及 LLM 產生的 `custom` driver（在 harness 中 `exec`，須定義 `read(config) -> dict`）。GPIO 後端優先序為 `lgpio`（function API、class API），其次 `RPi.GPIO`；I2C 使用 `smbus2`。

設計原則是「誠實」：讀不到真實值就拋出帶錯誤碼的 `HWError`（`no_device`、`bus_error`、`timeout`、`out_of_range`、`gpio_unavailable`、`lib_missing`、`bad_code`），不假造資料、不補零。`--selftest` 模式永遠只印出一行 JSON 且 exit code 為 0，作為部署驗證契約；正常模式依 `config.json` 的 `interval_s`（預設 3 秒）迴圈讀值，成功時寫 Firestore 讀值文件、失敗時寫狀態文件。

### `prophet_service/`（FastAPI，預設 port 8765）

以 [Prophet](https://facebook.github.io/prophet/) 取代 LLM 猜曲線的時間序列預測服務。`POST /predict` 接收歷史讀值（`timestamp` 為 epoch ms、`value` 為數值），依 `interval_minutes`（預設 60）分桶取平均後 fit 模型（daily + weekly seasonality、95% 區間），回傳未來 `horizon_hours`（預設 24）小時的 `yhat` / `yhat_lower` / `yhat_upper`。**此服務沒有 authentication**，且 CORS 全開，見上方安全警告。

### `digital_twin/`（純標準函式庫，REST port 8105）

家戶用水物理模擬器（`twin_engine.py`，無外部相依）：水箱水位、流量、土壤濕度、漏水、TDS、三顆閥門（Valve IN / 1 / 2）與自動化規則（漏水緊急隔離、低水位自動補水至目標水位、高 TDS 分流、降雨抑制澆水、凍結警示、異常流量警示等），並內建多個 demo 情境（`morning_garden`、`overnight_leak`、`poor_water_divert`、`good_water` 等）。情境規格、感測器套件與 12 情境決策矩陣見 [`DEMO_SCENARIOS.md`](DEMO_SCENARIOS.md)。

### `deploy_cli.py`

命令列一鍵部署：依序呼叫 `deploy_service` 的 `/pipeline/research` → `/pipeline/deploy-draft` → `/hardware/diagram`，selftest 未通過時中止（`--force` 可強制繼續；`--force-research` 跳過本地 catalog 強制走網路研究 + LLM codegen），最後把配線圖 PNG 存到 `--out-diagram` 指定路徑。服務位址可用 `SCV_DEPLOY_SERVICE` 覆寫（預設 `http://127.0.0.1:8767`）。

> 注意：CLI 目前把 API key 寫死在程式碼中（與 [#1](https://github.com/min20120907/SCV-Water-Services/issues/1) 同源）。若你已輪替金鑰，CLI 需同步修改才能通過驗證。

## 安裝與執行

需求：Python 3（Pi driver 目標為 3.13）。各服務各自建立 venv：

```bash
# deploy_service（port 8767）
python3 -m venv .venv-deploy
.venv-deploy/bin/pip install -r deploy_service/requirements.txt
SCV_WATER_API_KEY='<your-random-key>' .venv-deploy/bin/python deploy_service/main.py
# 或：cd deploy_service && ../.venv-deploy/bin/uvicorn main:app --host 0.0.0.0 --port 8767
# 亦可使用 ./deploy_service/start.sh（以 python3 執行 main.py）

# prophet_service（port 8765）
python3 -m venv .venv-prophet
.venv-prophet/bin/pip install -r prophet_service/requirements.txt
.venv-prophet/bin/python prophet_service/main.py
# 或：cd prophet_service && ../.venv-prophet/bin/uvicorn main:app --host 0.0.0.0 --port 8765

# digital_twin（無需安裝相依套件）
./digital_twin/run_twin.sh --test              # 自動化自我測試
./digital_twin/run_twin.sh --server            # REST API，預設 :8105（--port 可改）
./digital_twin/run_twin.sh --scenario good_water
```

兩個 FastAPI 服務的 port 都可用環境變數 `PORT` 覆寫（`deploy_service` 預設 8767、`prophet_service` 預設 8765），並綁定 `0.0.0.0`。

部署一顆感測器到 Pi（需先啟動 `deploy_service`，且 research 流程需要可連線的本地 LLM endpoint，見下）：

```bash
python3 deploy_cli.py "YF-S201 water flow meter" --site 1 --host <pi-host> --user pi
```

Pi 端 driver 的相依套件（`smbus2`、`lgpio`/`RPi.GPIO`、`firebase-admin`）定義在 `deploy_service/pi_driver/requirements.txt`；正常部署流程會在 Pi 上自動建立共用 venv 並安裝，毋須手動處理。

### 測試

```bash
python3 deploy_service/pi_driver/test_driver.py          # driver 邏輯（免硬體）
python3 deploy_service/sensors_deploy.py                  # research pipeline 離線自我檢查
python3 deploy_service/test/test_venv_setup.py -v         # venv 共用與 device_id 防護（需 deploy_service 相依）
cd deploy_service/test/pi-sim && ./run.sh up              # 以容器模擬 Pi 跑完整 SSH 部署路徑
```

`pi-sim` 是具 systemd、sshd 與 arm64 userland 的特權 Debian 容器；GPIO 接線本身仍需實體 Pi 驗證。

## 設定（環境變數）

下表只列名稱與用途，不含任何值；金鑰與憑證請勿 commit 進 repo。

| 變數 | 用於 | 說明 |
| --- | --- | --- |
| `SCV_WATER_API_KEY` | deploy_service | API key；**必須設定**，未設定時會落回寫死的預設值（[#1](https://github.com/min20120907/SCV-Water-Services/issues/1)），且應輪替舊值 |
| `FIREBASE_SERVICE_ACCOUNT` | deploy_service | Firebase service account JSON（字串）；未設定時改讀 `~/.config/scv_water/firebase_service_account.json` 等路徑 |
| `SCV_SSH_KEY` | deploy_service | 連 Pi 的 SSH 私鑰路徑；未設定時自動探索 `~/.ssh/` 或 ssh-agent |
| `PORT` | deploy_service / prophet_service | 監聽 port（預設 8767 / 8765） |
| `SCV_OPENCODE_BIN` | deploy_service | agent 部署使用的 OpenCode 執行檔（預設 `opencode`） |
| `SCV_AGENT_TIMEOUT` | deploy_service | agent 部署逾時秒數（預設 600） |
| `SCV_AGENT_PUSH_INTERVAL` | deploy_service | agent 進度寫入 Firestore 的間隔秒數（預設 5） |
| `SCV_WIRING_CACHE` | deploy_service | 配線圖產出快取目錄 |
| `FRITZING_BIN` | deploy_service | Fritzing 執行檔路徑（配線圖功能需要） |
| `SCV_DEPLOY_SERVICE` | deploy_cli.py | deploy_service 位址（預設 `http://127.0.0.1:8767`） |

其他寫死在程式碼中的外部相依（目前不可由環境變數調整）：

- Research / codegen 呼叫本地 LLM 的 OpenAI 相容 endpoint `http://127.0.0.1:8088/v1/chat/completions`（模型名稱亦寫死）；沒有這個服務，未知感測器的 research 與 legacy `/pipeline/deploy` 的 schema 產生會失敗（本地 catalog 型號不需 LLM 即可 research，但仍需 SSH 到 Pi 做 selftest）。
- 未知感測器的 datasheet 研究會抓取 DuckDuckGo HTML（失敗時 fallback Bing）搜尋結果。
- Firestore 專案 ID 寫死在 `sensors_deploy.py`；web API key 則嘗試從同層的 `scv_water_dashboard/lib/firebase_options.dart` 解析（該目錄不在本 repo 內）。
- 配線圖需要 repo 外的 `wiring_gen/` 與 Fritzing；`digital_twin` 與 `prophet_service` 不需要這些。

## Endpoints 一覽

### deploy_service（:8767，全部要求 `X-API-Key`）

| Method & path | 用途 |
| --- | --- |
| `GET /health` | Liveness |
| `POST /pipeline/research` | 型號正規化 / datasheet 研究 / LLM codegen + Pi 上 selftest 驗證閘門 |
| `POST /pipeline/deploy-draft` | 部署已驗證 draft：systemd user unit + Firestore schema 註冊 |
| `POST /pipeline/deploy` | Legacy 一鍵：LLM schema → SSH 部署 → 配線圖 → Firestore |
| `POST /deploy` / `POST /undeploy` | SSH 安裝 / 移除感測器 driver |
| `GET /deploy/status/{device_id}` | 查詢 Pi 上 systemd unit 狀態與最近 journal |
| `POST /hardware/diagram` | 產生 Fritzing 配線圖（PNG / SVG / wiring table） |
| `GET`、`POST /hardware/inspect` | SSH 檢查 Pi 的感測器程序、USB、I2C、GPIO |
| `POST /register` / `GET /registered` | 外網 Pi 自行註冊 / 列出已註冊裝置（記憶體註冊表） |
| `GET /scan` | 區網探索 Pi（mDNS + ARP + port scan，MAC 前綴過濾） |
| `POST /agent/deploy` | 排入非同步 OpenCode 部署，立即回傳 `job_id` |
| `GET /agent/jobs/{job_id}` | 查詢部署工作（Firestore `deploy_jobs`，記憶體 fallback） |

### prophet_service（:8765，無 authentication）

| Method & path | 用途 |
| --- | --- |
| `GET /health` | Liveness |
| `POST /predict` | 以歷史讀值做 Prophet 預測，回傳 `yhat` 與信賴區間 |

### digital_twin（:8105，無 authentication）

| Method & path | 用途 |
| --- | --- |
| `GET /health` | Liveness |
| `GET /`、`/status`、`/state` | 目前模擬狀態 JSON |
| `GET`、`POST /step` | 推進模擬 1 秒並回傳狀態 |
| `POST /scenario/{name}` | 切換到指定情境並回傳狀態 |

## 專案結構

```text
.
├── deploy_service/
│   ├── main.py               # FastAPI 部署服務（research / deploy / scan / agent）
│   ├── sensors_deploy.py     # 感測器 catalog、datasheet 研究、LLM codegen、pin 分配
│   ├── hardware_diagram.py   # Fritzing 配線圖產生
│   ├── pi_driver/
│   │   ├── driver.py         # Pi 端實體感測器 driver（selftest 契約）
│   │   ├── test_driver.py    # driver 邏輯測試
│   │   └── requirements.txt  # Pi 端相依
│   ├── skills/
│   │   └── pi-sensor-deploy.md  # OpenCode agent 部署規範
│   ├── test/                 # venv/agent 測試與 pi-sim 容器
│   ├── requirements.txt
│   └── start.sh
├── prophet_service/
│   ├── main.py               # Prophet 預測服務
│   ├── requirements.txt
│   └── start.sh
├── digital_twin/
│   ├── twin_engine.py        # 物理模擬、規則引擎、REST server、自我測試
│   └── run_twin.sh
├── deploy_cli.py             # 命令列一鍵部署
├── DEMO_SCENARIOS.md         # 感測器套件、閥門配置、12 情境決策矩陣
└── docs/
    └── architecture.svg
```

## 已知限制

以下為目前已知的問題，詳見對應 issue；使用前請先評估：

- **寫死的預設 API key**（[#1](https://github.com/min20120907/SCV-Water-Services/issues/1)）：未設定 `SCV_WATER_API_KEY` 時 `deploy_service` 使用程式碼內預設值，`deploy_cli.py` 亦寫死同一把 key。必須設定環境變數並輪替舊值。
- **CORS 全開 + Prophet 無驗證**（[#2](https://github.com/min20120907/SCV-Water-Services/issues/2)）：兩個 FastAPI 服務皆 `allow_origins=["*"]` 且允許 credentials；`prophet_service` 完全沒有 authentication。勿直接暴露於公開網路。
- **SSH host key 不驗證**（[#3](https://github.com/min20120907/SCV-Water-Services/issues/3)）：Paramiko 使用 `AutoAddPolicy`，接受任意 host key。
- **Firestore 跨 repo 契約不一致**（[#4](https://github.com/min20120907/SCV-Water-Services/issues/4)）：Pi driver 寫入的 collection/document 路徑與 Dashboard 讀取的路徑不一致，實體 Pi 讀值可能不會顯示在前端。
- **感測器 decoder 數值錯誤**（[#6](https://github.com/min20120907/SCV-Water-Services/issues/6)）：BME280、HC-SR04、DHT22、YF-S201、BH1750、MPU6050 的解碼/換算存在已知錯誤，讀值不可直接信任；既有測試是從錯誤程式碼反推的，不能作為正確性依據。
- **Async endpoint 內含阻塞呼叫**（[#7](https://github.com/min20120907/SCV-Water-Services/issues/7)）：SSH、LLM、區網掃描等同步阻塞操作直接跑在 async handler 中，會卡住 event loop；`_exec_command` 另有 deadlock 風險。長時間的 research/deploy 請求期間，其他請求可能被拖慢。
- **注入與 SSRF 風險**（[#8](https://github.com/min20120907/SCV-Water-Services/issues/8)）：部分請求欄位被拼進遠端 shell 指令，SSH 目標與金鑰路徑可由請求指定，datasheet 網頁抓取亦有 SSRF 面向；這也是 API key 與網路隔離不可省略的原因。
- **外部相依不在 repo 內**：本地 LLM endpoint（`127.0.0.1:8088`）、`wiring_gen/`、Fritzing、Dashboard 的 `firebase_options.dart` 都假設存在於部署機器上；缺了對應功能會直接失敗。
- **無 CI、無 lockfile**：repo 內沒有 CI workflow，`requirements.txt` 只給版本下限（`>=`），不同時間安裝可能得到不同相依版本。
- **狀態多為本機檔案/記憶體**：research registry、pin registry 是 `deploy_service/` 下的 JSON 檔；裝置註冊表與 agent job 快取在記憶體中，服務重啟即遺失（agent job 以 Firestore 為準）。
- **Legacy `/deploy` 的 driver 無硬體讀取實作**：該路徑產生的 driver 會明確拋出錯誤並要求改走 `/pipeline/research` + `/pipeline/deploy-draft`，請勿依賴 legacy 路徑取得真實讀值。

## 相關 repo

- [SCV-Water-Dashboard](https://github.com/min20120907/SCV-Water-Dashboard) — Flutter 前端（即時儀表、圖表、部署 UI）
- [SCV-Water-Emulator](https://github.com/min20120907/SCV-Water-Emulator) — Flutter emulator，餵入示範資料到 Firestore
- [scv.github.io](https://github.com/min20120907/scv.github.io) — 專案介紹頁
