"""UI check: run Home Assistant against a synthetic Kocom wallpad and drive its frontend.

Usage: python devtools/ui_check/check.py --out DIR
DIR must be absent or empty. Starts the synthetic wallpad (wallpad.py) and Home Assistant itself on
127.0.0.1 with a fresh temporary configuration, completes onboarding, logs in through HA's own login
page, adds Kocom Wallpad through the config flow pointed at the synthetic wallpad, opens its devices
at desktop and phone widths and stops both. Screenshots, the HA log (stdout and stderr) and what HA
sent to the wallpad go to DIR. Prints PASS and exits 0 only when every step passed, HA connected to
the wallpad and the HA log holds HA's custom-integration warning and no Kocom error.
"""

from __future__ import annotations

import argparse
import http.client
import re
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterable, Sequence
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))

import drive  # noqa: E402
from wallpad import Wallpad  # noqa: E402

DOMAIN = "kocom_wallpad"
LOG_NAME = "home-assistant.log"
SENT_NAME = "sent-to-wallpad.hex"
READY_TIMEOUT = 240.0
STOP_TIMEOUT = 60.0
CONFIG = """homeassistant:
  name: 코콤 월패드 화면 검증
  country: KR
  language: ko
  time_zone: Asia/Seoul
  unit_system: metric
  latitude: 37.5
  longitude: 127.0
  elevation: 0
http:
  server_host: 127.0.0.1
  server_port: {port}
frontend:
config:
recorder:
template:
  - sensor:
      - name: 검증 보일러 전력
        unique_id: kocom_preview_boiler_power
        default_entity_id: sensor.kocom_preview_boiler_power
        device_class: power
        unit_of_measurement: W
        state: "{{{{ 10 }}}}"
    binary_sensor:
      - name: 검증 보일러 난방
        unique_id: kocom_preview_boiler_heating
        default_entity_id: binary_sensor.kocom_preview_boiler_heating
        state: "{{{{ false }}}}"
"""
# A record's header line in HA's console format (homeassistant/bootstrap.py):
# "%(asctime)s.%(msecs)03d %(levelname)s (%(threadName)s) [%(name)s] %(message)s", datefmt
# "%Y-%m-%d %H:%M:%S". Every following line up to the next header line belongs to the record. A thread
# name may hold parentheses (Python names unnamed threads "Thread-3 (_run)").
RECORD = re.compile(
    r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3} (?P<level>[A-Z]+) \(.*?\) \[[^\]]*\]( |$)"
)
# A traceback frame as Python's traceback module formats it: "  File "...", line N, in f", and the
# same line behind the "|" margins it adds for the sub-exceptions of an ExceptionGroup.
INTEGRATION_FRAME = re.compile(
    r'^[\s|]*File "[^"]*custom_components[/\\]kocom_wallpad[/\\][^"]*", line \d+'
)
CUSTOM_WARNING = re.compile(
    r"^\S+ \S+ WARNING \([^)]*\) \[homeassistant\.loader\] "
    r"We found a custom integration kocom_wallpad which has not been tested"
)


def log_records(lines: Iterable[str]) -> list[list[str]]:
    """Group log lines into records: a header line plus its continuation lines."""
    records: list[list[str]] = []
    for line in lines:
        if RECORD.match(line):
            records.append([line])
        elif records:
            records[-1].append(line)
    return records


def scan_log(lines: Iterable[str]) -> list[str]:
    """Return each ERROR/CRITICAL record naming kocom_wallpad and each integration traceback frame."""
    lines = list(lines)
    found = []
    for record in log_records(lines):
        header = RECORD.match(record[0])
        if (
            header
            and header["level"] in ("ERROR", "CRITICAL")
            and any(DOMAIN in line for line in record)
        ):
            found.append("\n".join(record))
    found.extend(line for line in lines if INTEGRATION_FRAME.match(line))
    return found


def log_verdict(out: Path) -> str | None:
    """Return why DIR/home-assistant.log fails the check, or None when it passes."""
    try:
        lines = (out / LOG_NAME).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as err:
        return f"cannot read {LOG_NAME}: {err}"
    if not any(CUSTOM_WARNING.match(line) for line in lines):
        return f"{LOG_NAME} lacks HA's custom-integration warning for {DOMAIN} (stderr not captured)"
    errors = scan_log(lines)
    if errors:
        return "Home Assistant logged Kocom errors:\n" + "\n".join(errors[:20])
    return None


def wallpad_verdict(connections: int, received: bytes) -> str | None:
    """Return why the wallpad exchange fails the check: no connection, or any byte HA sent."""
    if connections == 0:
        return "Home Assistant never connected to the synthetic wallpad"
    if received:
        return f"Home Assistant sent {len(received)} bytes to the wallpad; the check issues no command"
    return None


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_ready(
    port: int,
    process: subprocess.Popen[bytes],
    timeout: float = READY_TIMEOUT,
    interval: float = 2.0,
) -> None:
    """Wait for HA's onboarding API; fail as soon as the child exits first or at the timeout."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"Home Assistant exited with {process.returncode} before it answered")
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("GET", "/api/onboarding")
            if conn.getresponse().status == 200:
                return
        except (OSError, http.client.HTTPException):
            pass
        finally:
            conn.close()
        time.sleep(interval)
    raise RuntimeError(f"Home Assistant did not answer on port {port} within {timeout:.0f} s")


def stop(process: subprocess.Popen[bytes]) -> None:
    """Terminate HA, kill it after 60 s, and reap it, also when the wait is interrupted."""
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=STOP_TIMEOUT)
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            process.wait()
        except BaseException:
            process.wait()
            raise
    except BaseException:
        if process.poll() is None:
            process.kill()
        process.wait()
        raise


def write_config(config: Path, port: int) -> None:
    (config / "configuration.yaml").write_text(CONFIG.format(port=port), encoding="utf-8")
    (config / "custom_components").mkdir()
    (config / "custom_components" / DOMAIN).symlink_to(ROOT / "custom_components" / DOMAIN)


def describe(err: BaseException) -> str:
    text = str(err).strip() or type(err).__name__
    return f"{type(err).__name__}: {text}"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="absent or empty output directory")
    args = parser.parse_args(argv)
    out: Path = args.out
    try:
        out = out.resolve()
        if out.exists() and (not out.is_dir() or any(out.iterdir())):
            print(f"FAIL: {out} exists and is not an empty directory", file=sys.stderr)
            return 1
        out.mkdir(parents=True, exist_ok=True)
    except OSError as err:
        print(f"FAIL: cannot use {out} as the output directory: {describe(err)}", file=sys.stderr)
        return 1

    failure: BaseException | None = None
    try:
        port = free_port()
        wallpad = Wallpad()
        try:
            wallpad.start()
            with tempfile.TemporaryDirectory(prefix="kocom-wallpad-ui-check-") as config:
                write_config(Path(config), port)
                with (out / LOG_NAME).open("wb") as log:
                    process = subprocess.Popen(
                        [sys.executable, "-B", "-m", "homeassistant", "--config", config, "--skip-pip"],
                        cwd=config,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                    )
                    try:
                        wait_ready(port, process)
                        drive.run(f"http://127.0.0.1:{port}", out, wallpad.port)
                    except BaseException as err:  # reported after HA is stopped
                        failure = err
                    finally:
                        stop(process)
                # The child is reaped and the log file closed; the temporary configuration is removed next.
        finally:
            try:
                wallpad.stop()  # reads every connection to its end; raises if one never ended
            finally:
                (out / SENT_NAME).write_text(wallpad.received.hex() + "\n", encoding="ascii")
        exchange = wallpad_verdict(wallpad.connections, bytes(wallpad.received))
        if failure is None and exchange is not None:
            failure = RuntimeError(exchange)
    except BaseException as err:
        failure = failure or err

    verdict = log_verdict(out)
    if failure is not None:
        reason = describe(failure)
        if verdict is not None:
            reason += "\n" + verdict
        print(f"FAIL: {reason}", file=sys.stderr)
        return 1
    if verdict is not None:
        print(f"FAIL: {verdict}", file=sys.stderr)
        return 1
    print(f"PASS: {len(list(out.glob('*.png')))} screenshots in {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
