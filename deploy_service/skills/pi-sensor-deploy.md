# 樹莓派感測器部署規範（pi-sensor-deploy）

當 OpenCode 收到感測器型號與目標場域時，依本規範完成「研究 → 盤點 → 驅動 → 常駐 → 驗收」。
**驅動開發語言不限**：Python、C（編譯成執行檔）、`arduino-cli` 韌體皆可；重點是遵守流程與驗收閘門。

## 輸入參數

| 參數 | 說明 |
| --- | --- |
| `model` | 感測器型號或規格描述（例如 `BH1750`、`YF-S201 水流量計`） |
| `site_id` | 目標場域 ID（Firestore `sites/{site_id}`） |
| `device_id` | 裝置 ID（僅含 `A-Za-z0-9_.-`，作為服務名與 Firestore 文件名） |
| `pi_host` | 樹莓派 SSH 主機（可能走 `~/.ssh/config` 的 `ProxyCommand`） |
| `pi_port` | SSH port（預設 22） |
| `pi_user` | SSH 使用者（連不上時可改用 `admin`） |

## (a) 上網查詢

1. 查詢 `model` 的：通訊協定（I2C / SPI / GPIO / UART / 1-Wire / USB）、暫存器與位址、接腳定義、工作電壓、資料格式。
2. 查詢「在 Raspberry Pi 上部署此感測器」的方式（套件、範例、注意事項）。
3. 把關鍵規格與來源網址記在最後的回報中。

## (b) SSH 連線與硬體盤點

SSH 到 `pi_host`（尊重 `~/.ssh/config`；`pi_user` 無法登入時改用 `admin`），在樹莓派上：

```bash
ls /dev/i2c-* /dev/spidev* 2>/dev/null
i2cdetect -y 1                # I2C 位址掃描（有安裝 i2c-tools 時）
gpioinfo 2>/dev/null | head   # 或 pinctrl / raspi-gpio
lsusb
uname -m                     # aarch64 / armv7l
```

- 依查到的規格安裝必要環境：`sudo apt-get install -y python3-venv i2c-tools spi-tools ...`、pip 套件、或 `arduino-cli`。
- 若匯流排尚未啟用（例如 I2C），使用 `sudo raspi-config nonint do_i2c 0` 或修改 `/boot/firmware/config.txt` 並重開機。
- 沒有免密碼 sudo 時，記錄哪些步驟被跳過，不要假裝安裝成功。

## (c) 驅動與上報程式

1. 撰寫驅動程式：**每次讀值都必須來自真實硬體**。讀不到就丟出錯誤（例如 `HWError("no_device", ...)`），
   **嚴禁假數據、模擬值、補零或預設值**。
2. Firebase 憑證：使用樹莓派上的 `~/.config/scv_water/firebase_service_account.json`（權限 `0600`）。
   若不存在，回報失敗並要求部署服務同步憑證。
3. 將讀值寫入 Firestore：

   ```
   {site_id}/water_reading/{device_id}/{device_id}
   ```

   每筆文件至少包含：`device_id`、`timestamp`（伺服器時間或 UTC ISO8601）、感測器欄位（真實數值）。
   Python 範例（firebase-admin）：

   ```python
   import firebase_admin
   from firebase_admin import credentials, firestore
   cred = credentials.Certificate("/home/USER/.config/scv_water/firebase_service_account.json")
   firebase_admin.initialize_app(cred)
   db = firestore.client()
   db.document(f"{site_id}/water_reading/{device_id}/{device_id}").set({
       "device_id": device_id,
       "timestamp": firestore.SERVER_TIMESTAMP,
       # ... 真實感測欄位 ...
   })
   ```

4. 將設備註冊到 `sites/{site_id}` 的 `sensors` map（保留原有內容）：

   ```python
   ref = db.collection("sites").document(site_id)
   snap = ref.get()
   sensors = {k: v for k, v in ((snap.to_dict() or {}).get("sensors") or {}).items()} if snap.exists else {}
   sensors[device_id] = {"id": device_id, "model": model, "type": "custom",
                         "fields": [...], "updated_at": "..."}
   ref.set({"sensors": sensors}, merge=True)
   ```

## (d) systemd --user 常駐

建立 `~/.config/systemd/user/scv-water-{device_id}.service`：

```ini
[Unit]
Description=SCV Water sensor driver - {device_id}
After=network.target

[Service]
Type=simple
WorkingDirectory=%h/scv_water_sensors/{device_id}
ExecStart=%h/scv_water_sensors/{device_id}/venv/bin/python %h/scv_water_sensors/{device_id}/driver.py --config %h/scv_water_sensors/{device_id}/config.json
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
```

（C 或 arduino-cli 專案可將 `ExecStart` 換成對應執行檔；路徑一律用絕對路徑或 `%h`。）

啟用：

```bash
mkdir -p ~/.config/systemd/user
systemctl --user daemon-reload
systemctl --user enable --now scv-water-{device_id}.service
loginctl enable-linger "$USER"    # SSH 斷線、重開機後仍持續運作
```

## (e) 嚴格驗收閘門

**只有下列三項全部成立才能回報成功：**

1. `systemctl --user is-active scv-water-{device_id}.service` 輸出為 `active`。
2. 實際讀到真實硬體數值（讀值的證據：欄位與數值，不得為假數據或補零）。
3. 該筆資料成功寫入 Firestore（讀回 `{site_id}/water_reading/{device_id}/{device_id}` 確認）。

任一項失敗（包含硬體未接線、I2C 掃不到裝置、憑證缺檔、服務起不來），必須**誠實回報失敗原因**，
把 `journalctl --user -u scv-water-{device_id}.service -n 50 --no-pager` 的關鍵訊息附上，不可宣告成功。

## 最終回報格式

最後一行必須是單行 JSON（部署服務會解析 `verified`）：

```
SCV_RESULT: {"verified": true, "device_id": "BH1750_AB12", "message": "..."}
```

`verified` 僅能在驗收閘門三項皆通過時為 `true`。
