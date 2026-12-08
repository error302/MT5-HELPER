"""Publish read-only chart packets; never enable or submit orders."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT),str(ROOT/"src")]
from chart_monitor.preview import account_journal_dir, unavailable,write_packet
from xauusd.schedule import TrialSchedule

COMMON=Path.home()/"AppData/Roaming/MetaQuotes/Terminal/Common/Files"
PACKET=COMMON/"XauSetupPreview"/"preview.csv"


def _session_path() -> Path:
    # Journals are per-account: read the configured demo account's session,
    # falling back to the legacy top-level file for old sessions.
    try:
        from dotenv import dotenv_values

        login = str(dotenv_values(ROOT / "var/secrets/demo_account.env").get("MT5_LOGIN") or "")
        if login.isdigit():
            candidate = account_journal_dir(ROOT, int(login)) / "session.json"
            if candidate.exists():
                return candidate
    except Exception:
        pass
    return ROOT / "var/demo/session.json"


def main():
    report=ROOT/"var/preview"
    report.mkdir(parents=True,exist_ok=True)
    (report/"observer.pid").write_text(str(os.getpid()),encoding="ascii")
    once="--once" in sys.argv
    session=json.loads(_session_path().read_text())
    schedule=TrialSchedule.from_metadata(session)
    while True:
        now=datetime.now(timezone.utc)
        if schedule.finished(now):
            write_packet(unavailable("Demo session ended; observer stopped",now=now),PACKET)
            break
        try:
            result=subprocess.run([sys.executable,str(ROOT/"scripts/preview_worker.py")],
                                  capture_output=True,text=True,timeout=25,cwd=ROOT,
                                  creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
            data=json.loads(result.stdout)
            if not data.get("ok"):raise RuntimeError(data.get("error_type","Native feed unavailable"))
            # Do not accept an arbitrary output path from a native response.
            if Path(data["common_files"]).resolve()!=COMMON.resolve():raise RuntimeError("Common folder mismatch")
            payload=data["preview"]
        except Exception as exc:
            payload=unavailable("Preview feed unavailable: "+type(exc).__name__,now=datetime.now(timezone.utc))
        write_packet(payload,PACKET)
        public={k:v for k,v in payload.items() if k!="account_login"}
        (report/"latest.json").write_text(json.dumps(public,indent=2),encoding="utf-8")
        print(json.dumps(public),flush=True)
        if once:break
        time.sleep(15)


if __name__=="__main__":main()
