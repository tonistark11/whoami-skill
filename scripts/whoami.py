#!/usr/bin/env python3
"""Read or record Whoami snapshots via the live Obsidian application."""

import argparse
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit


SKILL = Path(__file__).resolve().parents[1]
SCRIPTS = SKILL / "scripts"
RESULT_PREFIX = "__WHOAMI_RESULT__:"
SECRET = re.compile(
    r"\b(?:y[01]_|t[01]_|AQAD-)[A-Za-z0-9._-]{12,}"
    r"|(?:[?&#]|&amp;)(?:access_token|auth|token|key|signature|sig|credential|x-amz-[\w-]+|x-goog-[\w-]+)=",
    re.IGNORECASE,
)
ISO_MSK = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?\+03:00")
COMMITMENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}")


class WhoamiError(Exception):
    def __init__(self, message, **details):
        super().__init__(message)
        self.details = details


def parse_msk(value, *, minute=False):
    if not isinstance(value, str) or not ISO_MSK.fullmatch(value):
        raise WhoamiError("Use an ISO date and time in Moscow time (+03:00).")
    try:
        moment = datetime.fromisoformat(value)
    except ValueError as exc:
        raise WhoamiError("Invalid date or time.") from exc
    if moment.utcoffset() != timedelta(hours=3):
        raise WhoamiError("Use +03:00.")
    if minute and (moment.second or moment.microsecond):
        raise WhoamiError("The briefing cutoff must be at a minute boundary.")
    return moment


def clean_text(value, field, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise WhoamiError(f"Invalid {field}.")
    value = value.strip()
    if SECRET.search(value) or "<!-- WHOAMI:" in value or "\x00" in value:
        raise WhoamiError(f"Remove credentials or reserved markers from {field}.")
    return value


def normalize_commitment(item, cutoff):
    if not isinstance(item, dict):
        raise WhoamiError("Every commitment must be an object.")
    key = item.get("id")
    if not isinstance(key, str) or not COMMITMENT_ID.fullmatch(key):
        raise WhoamiError("Use a stable ASCII commitment ID without spaces.")
    direction = item.get("direction")
    status = item.get("status")
    if direction not in ("mine", "theirs") or status not in ("open", "done", "cancelled"):
        raise WhoamiError("Invalid commitment direction or status.")
    observed = parse_msk(item.get("observed_at"))
    if observed > cutoff:
        raise WhoamiError(f"Commitment {key} has evidence after the briefing cutoff.")
    due = item.get("due")
    if due is not None:
        try:
            if date.fromisoformat(due).isoformat() != due:
                raise ValueError
        except (ValueError, TypeError) as exc:
            raise WhoamiError(f"Invalid due date on commitment {key}.") from exc
    source = clean_text(item.get("source"), "source", 1400)
    try:
        if urlsplit(source).scheme != "https" or not urlsplit(source).hostname:
            raise ValueError
    except ValueError as exc:
        raise WhoamiError(f"Use an HTTPS primary source URL on commitment {key}.") from exc
    evidence = item.get("evidence")
    if evidence is not None:
        evidence = clean_text(evidence, "evidence", 1000)
    if status != "open" and not evidence:
        raise WhoamiError(f"Closing commitment {key} requires confirmation in evidence.")
    return {
        "id": key,
        "direction": direction,
        "actor": clean_text(item.get("actor"), "actor", 160),
        "recipient": clean_text(item.get("recipient"), "recipient", 160),
        "action": clean_text(item.get("action"), "action", 1000),
        "due": due,
        "status": status,
        "source": source,
        "observed_at": observed.isoformat(timespec="microseconds"),
        "evidence": evidence,
    }


def normalize_record(data):
    if not isinstance(data, dict):
        raise WhoamiError("Expected one briefing object as JSON.")
    cutoff = parse_msk(data.get("as_of"), minute=True)
    brief = clean_text(data.get("brief"), "brief", 22000)
    coverage = data.get("coverage")
    if coverage is not None:
        coverage = clean_text(coverage, "coverage", 3000)
    commitments = data.get("commitments", [])
    if not isinstance(commitments, list) or len(commitments) > 40:
        raise WhoamiError("Expected up to 40 commitment events for one briefing.")
    return {
        "as_of": cutoff.isoformat(timespec="minutes"),
        "brief": brief,
        "coverage": coverage,
        "commitments": [normalize_commitment(item, cutoff) for item in commitments],
    }


def invoke_obsidian(vault, bridge, payload):
    code = "const input = " + json.dumps(payload, ensure_ascii=False) + ";\n"
    code += (SCRIPTS / "vault.js").read_text(encoding="utf-8")
    if len(code.encode("utf-8")) > 60 * 1024:
        raise WhoamiError("Briefing and events exceed the Obsidian payload limit.")
    with tempfile.TemporaryDirectory(prefix="whoami-") as tmp:
        script = Path(tmp) / "whoami.js"
        script.write_text(code, encoding="utf-8")
        command = [
            sys.executable, str(bridge), "eval-file", str(script), "--active-vault", str(vault),
            "--async", "--json",
        ]
        completed = subprocess.run(command, capture_output=True, encoding="utf-8", check=False)
    try:
        report = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise WhoamiError(
            "The helper returned no verifiable response. Verify in Obsidian before retrying.",
            execution_phase="unknown",
        ) from exc
    if report.get("status") != "ok" or report.get("execution_phase") != "completed":
        details = {
            key: report.get(key)
            for key in ("status", "execution_phase", "recovery_required")
        }
        diagnostic = SECRET.sub("[скрыто]", report.get("stderr") or "").strip()[:800]
        raise WhoamiError(diagnostic or "Obsidian could not complete the command.", **details)
    for line in report.get("stdout", "").split("\n"):
        line = line.removeprefix("=> ")
        if line.startswith(RESULT_PREFIX):
            return json.loads(line[len(RESULT_PREFIX):])
    raise WhoamiError(
        "Obsidian confirmed execution without readback. Inspect the snapshot before retrying.",
        execution_phase="completed",
        recovery_required=False,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vault", type=Path, help="Override the local config with an exact vault path.")
    parser.add_argument("--bridge", type=Path, help="Override the local config with the Python bridge path.")
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("context", "inspect"):
        commands.add_parser(command).add_argument("--as-of", required=True)
    commands.add_parser("record").add_argument("--input", type=Path, required=True)
    args = parser.parse_args()
    try:
        config_path = SKILL / "config.json"
        config = {}
        if (args.vault is None or args.bridge is None) and config_path.is_file():
            config = json.loads(config_path.read_text(encoding="utf-8"))
            if not isinstance(config, dict):
                raise WhoamiError("Expected a JSON object in config.json.")
        vault = args.vault or Path(config.get("vault") or "")
        bridge = args.bridge or Path(config.get("obsidian_bridge") or "")
        if not vault.is_absolute() or not vault.is_dir():
            raise WhoamiError("Set the absolute path to the Obsidian vault in config.json or --vault.")
        if not bridge.is_absolute() or not bridge.is_file():
            raise WhoamiError("Set the absolute path to the Python Obsidian bridge in config.json or --bridge.")
        vault = vault.resolve(strict=True)
        if args.command == "record":
            payload = normalize_record(json.loads(args.input.read_text(encoding="utf-8")))
        else:
            cutoff = parse_msk(args.as_of, minute=args.command == "inspect")
            precision = "microseconds" if cutoff.second or cutoff.microsecond else "minutes"
            payload = {"as_of": cutoff.isoformat(timespec=precision)}
        payload.update(command=args.command, vault=str(vault))
        result = invoke_obsidian(vault, bridge, payload)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except WhoamiError as exc:
        # A transport-level status can be "outcome_unknown"; retain it for recovery.
        details = {"status": "error", **exc.details}
        print(json.dumps({**details, "message": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    except (OSError, TypeError, ValueError):
        print(json.dumps({"status": "error", "message": "Could not read Whoami configuration or JSON."}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
