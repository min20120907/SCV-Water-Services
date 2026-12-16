#!/usr/bin/env python3
"""
SCV Water 一鍵自動化部署 CLI
兩段式驗證部署：research（LLM 推導規格 + 實機 selftest）
               -> deploy-draft（systemd 服務 + Firestore schema）
               -> hardware/diagram（實體配線圖）
"""
import argparse
import base64
import json
import os
import sys
import urllib.error
import urllib.request

DEFAULT_SERVICE = os.environ.get("SCV_DEPLOY_SERVICE", "http://127.0.0.1:8767")
API_KEY = "scv-water-2026-secure-key"


def _post(path: str, payload: dict, timeout: int) -> dict:
    """POST JSON to the deploy service; raise RuntimeError with the server detail."""
    req = urllib.request.Request(
        DEFAULT_SERVICE + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-API-Key": API_KEY},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return json.loads(res.read())
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"{path} → HTTP {e.code}: {detail}")
    except Exception as e:  # noqa: BLE001 - connection refused, timeout, bad JSON...
        raise RuntimeError(f"{path} failed: {e}")


def main():
    parser = argparse.ArgumentParser(description="SCV Water 一鍵自動化感測器部署器")
    parser.add_argument("model", help="感測器型號或中文規格描述 (例如: 'BH1750 光照強度感測器', 'YF-S201 水流量計')")
    parser.add_argument("--site", default="1", help="綁定之場域 ID (預設: 1)")
    parser.add_argument("--site-name", default="Emulator Bathroom", help="場域名稱")
    parser.add_argument("--host", default="ssh.labertus.online", help="樹莓派 SSH 主機名稱 (預設: ssh.labertus.online)")
    parser.add_argument("--user", default="pi", help="SSH 使用者名稱 (預設: pi，自動 fallback 至 admin)")
    parser.add_argument("--port", type=int, default=22, help="SSH 連接埠")
    parser.add_argument("--device-id", default=None, help="自訂裝置 ID (預設由 AI 自動命名)")
    parser.add_argument("--out-diagram", default="/home/min20120907/Documents/Academic_and_Research/scv_water/latest_wiring_diagram.png",
                        help="配線圖輸出路徑")
    parser.add_argument("--force", action="store_true", help="即使實機 selftest 未通過仍部署")
    parser.add_argument("--force-research", action="store_true", help="跳過本地 catalog，強制走網路研究 + LLM codegen")

    args = parser.parse_args()

    print("🚀 [1/3] RESEARCH：LLM 推導規格 + 實機 selftest ...")
    try:
        research = _post("/pipeline/research", {
            "model": args.model,
            "site_id": args.site,
            "site_name": args.site_name,
            "place": args.model,
            "device_id": args.device_id,
            "pi_host": args.host,
            "pi_port": args.port,
            "pi_user": args.user,
            "force_research": args.force_research,
        }, timeout=480)
    except RuntimeError as e:
        print(f"❌ RESEARCH 失敗: {e}")
        sys.exit(1)

    dev_id = research.get("device_id")
    verified = bool(research.get("verified"))
    print(f"   • 裝置 ID: {dev_id}")
    print(f"   • 實機驗證: {'✅ 通過' if verified else '❌ 失敗'}")
    print(f"   • 量測值: {research.get('readings')}")
    print(f"   • 欄位: {[f.get('key') for f in research.get('fields') or []]}")

    if not verified and not args.force:
        print("\n❌ 硬體驗證失敗，中止部署。")
        print(f"   {research.get('message', '')}")
        print("   （確認接線與電源後重試，或加上 --force 強制部署）")
        sys.exit(1)
    if not verified:
        print("⚠️  未通過驗證，但已指定 --force，繼續部署。")

    print("\n🚀 [2/3] DEPLOY-DRAFT：安裝 systemd 服務 + 註冊 Firestore schema ...")
    try:
        draft = _post("/pipeline/deploy-draft", {
            "device_id": dev_id,
            "model": args.model,
            "site_id": args.site,
            "site_name": args.site_name,
            "place": args.model,
            "force": args.force,
            "pi_host": args.host,
            "pi_port": args.port,
            "pi_user": args.user,
        }, timeout=300)
    except RuntimeError as e:
        print(f"❌ DEPLOY-DRAFT 失敗: {e}")
        sys.exit(1)
    if not draft.get("success"):
        print(f"❌ 服務未啟動: {draft.get('message')}")
        for line in draft.get("logs") or []:
            print(f"   {line}")
        sys.exit(1)
    print(f"   • 服務: {draft.get('service')}")
    print(f"   • {draft.get('message')}")

    print("\n🚀 [3/3] DIAGRAM：產生實體配線圖 ...")
    diagram = None
    try:
        diagram = _post("/hardware/diagram", {
            "site_id": args.site,
            "site_name": args.site_name,
            "sensors": [{"id": dev_id, "name": args.model, "description": args.model}],
        }, timeout=180)
    except RuntimeError as e:
        print(f"⚠️  配線圖產生失敗（服務已部署，不影響）: {e}")

    if diagram:
        png_b64 = diagram.get("png_base64") or ""
        if png_b64:
            out = os.path.abspath(os.path.expanduser(args.out_diagram))
            os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
            with open(out, "wb") as f:
                f.write(base64.b64decode(png_b64))
            print(f"   • 實體配線圖: {out}")
        else:
            print("⚠️  伺服器未回傳配線圖 PNG")
        for w in diagram.get("wiring_table") or []:
            print(f"   [ {w.get('sensor')} ] {w.get('sensor_pin')} ──> 樹莓派 {w.get('pi_pin')} ({w.get('function')})")

    print("\n🎉 完成。")


if __name__ == "__main__":
    main()
