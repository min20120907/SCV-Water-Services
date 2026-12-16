# SCV Water Services

End-to-end smart household water monitoring and control: real sensors on a
Raspberry Pi publish to Firestore, Flutter apps visualise them, and a set of
FastAPI/Python services research, verify, deploy and simulate the hardware.

![SCV Water Services architecture](docs/architecture.svg)

## Repository layout

| Path | What it is |
| --- | --- |
| `deploy_service/` | FastAPI deploy service, the real-hardware Pi driver (`pi_driver/driver.py`), the sensor research/codegen pipeline (`sensors_deploy.py`), wiring-diagram helpers, and a Raspberry Pi stand-in for tests (`test/pi-sim/`) |
| `prophet_service/` | FastAPI service that turns historical readings into Prophet forecasts |
| `digital_twin/` | Dependency-free household water physics simulator with REST server and scenarios |
| `deploy_cli.py` | One-command pipeline: sensor description → research → deploy → wiring diagram |
| `DEMO_SCENARIOS.md` | Sensor suite, valve allocation, 12-scenario decision matrix, daily timeline, twin rules |

Companion apps in the same workspace (separate Flutter/Firebase projects):

| Path | What it is |
| --- | --- |
| `scv_water_dashboard/` | Flutter dashboard: live gauges, charts, deploy UI against `deploy_service` and `prophet_service` |
| `scv_water_emu/` | Flutter emulator that feeds demo data into Firestore |
| `flutter-water/` | Flutter mobile app |
| `wiring_gen/` | Sensor code → validated wiring IR → PinViz SVG + Fritzing `.fzz` |
| `pi_image/` | Raspberry Pi first-boot setup, SSH deployment and remote-control scripts |
| `cloud_functions/` | Firebase Cloud Function acting as an SSH relay from the app to the Pi |
| `tools/` | Fritzing build and wiring render helpers |

## Deploy service

`deploy_service/main.py` is the backend the dashboard talks to. Besides the
legacy SSH deploy, it runs a research pipeline for a sensor the catalogue does
not know yet:

1. **Research** – normalise the model name, search datasheets, ask the LLM for
   protocol, pins and fields, and generate a driver.
2. **Verify on the Pi** – upload the driver, run `driver.py --selftest`, retry
   with an LLM fix loop while the failure is a code error, and record the
   evidence in `research_registry.json`.
3. **Deploy** – install a systemd user unit, register the sensor schema in
   Firestore, and expose it to the app.

Key endpoints:

| Method & path | Purpose |
| --- | --- |
| `GET /health` | Liveness |
| `POST /pipeline/research` | Research + codegen + on-Pi selftest gate |
| `POST /pipeline/deploy-draft` | Deploy a verified draft (systemd unit + Firestore schema) |
| `POST /pipeline/deploy` | Legacy one-shot: LLM schema → SSH deploy → diagram → Firestore |
| `POST /deploy` / `POST /undeploy` | SSH install / remove a sensor driver |
| `GET /deploy/status/{device_id}` | Deployment status (stub) |
| `POST /hardware/diagram` | Generate a wiring diagram |
| `GET / POST /hardware/inspect` | Inspect a Pi's running sensors, USB and I2C devices over SSH |
| `POST /register` / `GET /registered` | Register / list devices |
| `GET /scan` | Discover Pis on the network (mDNS + ARP) |
| `POST /agent/deploy` | Queue a headless OpenCode deployment; returns `job_id` immediately |
| `GET /agent/jobs/{job_id}` | Read a `deploy_jobs/{job_id}` document (Firestore, memory fallback) |

All endpoints require `X-API-Key`, defaulting to `scv-water-2026-secure-key`
(override with `SCV_WATER_API_KEY`).

### Running it

```bash
pip install -r deploy_service/requirements.txt
./deploy_service/start.sh            # port 8767 by default
```

Firebase credentials come from `FIREBASE_SERVICE_ACCOUNT` or
`~/.config/scv_water/firebase_service_account.json`.

### Deploying a sensor to a Pi

On the Pi each device gets its own directory with `driver.py`, `config.json`
and a `venv` that is a **symlink to one shared venv** at
`~/scv_water_sensors/venv` – a full venv with `firebase-admin` is ~85 MB, so
sharing it keeps the SD card from filling up. `POST /undeploy` removes the
device directory again.

SSH connects as the requested user (default `pi`) and falls back to `admin`,
using `$SCV_SSH_KEY` or `~/.ssh/{id_ed25519,id_rsa,id_ecdsa}`; `~/.ssh/config`
`ProxyCommand` entries (e.g. cloudflared tunnels) are honoured.

From the command line:

```bash
python deploy_cli.py "YF-S201 water flow meter" --site 1 \
    --host ssh.labertus.online --user pi
```

### The Pi driver

`deploy_service/pi_driver/driver.py` targets a Raspberry Pi Zero 2 W running
Python 3.13. Catalogue types: `bh1750`, `bme280`, `hcsr04`, `yf_s201`,
`dht22`, and LLM-generated `custom` drivers. It is honest by design: a read
that cannot produce a real value raises `HWError` – no fake data and no
zero-filling. GPIO uses `lgpio` (function API > class API) with `RPi.GPIO` as
fallback.

### Testing

```bash
# driver logic, no hardware needed
python3 deploy_service/pi_driver/test_driver.py

# venv sharing + device_id guard regression tests (needs deploy_service deps)
python3 deploy_service/test/test_venv_setup.py -v

# full SSH deploy path against a Pi stand-in container
cd deploy_service/test/pi-sim && ./run.sh up
```

`pi-sim` is a privileged Debian container with systemd, sshd and arm64
userland; it exercises the real deployment path without hardware (the GPIO
header is the honest limit – wiring still needs a real Pi).

### Async agent deployment (phone → OpenCode → Firestore)

`POST /agent/deploy` takes the sensor description and target, writes a
`deploy_jobs/{job_id}` document, starts a background thread and returns at
once. The thread runs `opencode run` with the deployment spec in
`deploy_service/skills/pi-sensor-deploy.md`, streams its output, and mirrors
progress into Firestore every few seconds (last 3000 characters).

A Flutter client can listen to `deploy_jobs/{job_id}`:

| Field | Type | Meaning |
| --- | --- | --- |
| `job_id` | string | `JOB_...` |
| `device_id` | string | target device id |
| `model` | string | requested sensor model |
| `site_id` | string | target site |
| `status` | string | `queued` → `running` → `completed` / `failed` |
| `step` | string | human-readable current step |
| `logs_tail` | string | last 3000 chars of OpenCode output |
| `verified` | bool | set at the end: strict acceptance gate passed |
| `exit_code` | int | set at the end |
| `firebase_synced` | bool | service account was synced to the Pi |
| `updated_at` | string | ISO-8601 timestamp |

## Prophet service

Replaces LLM curve guessing with real time-series forecasting.

```bash
pip install -r prophet_service/requirements.txt
./prophet_service/start.sh           # port 8765
```

- `POST /predict` – Prophet forecast from historical readings
- `GET /health` – liveness probe

## Digital twin

A standard-library household water model (tank level, flow, soil moisture,
leaks, TDS, valves) with automation rules and demo scenarios:

```bash
./digital_twin/run_twin.sh --test          # automated test suite
./digital_twin/run_twin.sh --server        # REST API on :8105
./digital_twin/run_twin.sh --scenario good_water
```

See `DEMO_SCENARIOS.md` for the physics, sensor suite and decision matrix.

## Wiring diagrams

`wiring_gen/` turns sensor driver code into a validated wiring IR, then renders
a PinViz SVG, a wiring table and a BOM, plus a Fritzing `.fzz` exported
headlessly to an image. See `wiring_gen/README.md` for setup (Fritzing AppImage,
PinViz) and examples.

## Pi image

`pi_image/` contains the first-boot setup (`setup_pi.sh`: MAC prefix, SSH,
dependencies, firewall, mDNS), SSH deployment and service control scripts.
See `pi_image/README.md`.

## Documentation

- `DEMO_SCENARIOS.md` – sensors, valves, scenarios, daily timeline, twin rules
- `deploy_service/skills/pi-sensor-deploy.md` – OpenCode Pi sensor deployment spec
- `wiring_gen/README.md` – wiring generator pipeline
- `pi_image/README.md` – Pi provisioning and remote control
- `scv_water_dashboard/README.md`, `scv_water_emu/README.md` – Flutter apps
