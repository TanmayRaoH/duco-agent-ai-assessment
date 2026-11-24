"""A resumable agent workflow with explicit states.

    evidence_review  -> read the four inputs (OCR, PDF, text) and the user's message
    insurer_lookup   -> match patients and ask the insurers (reads only)
    financial_validation -> run the COB engine and check every figure independently
    output_generation    -> verify and write the response, breakdown, letters, visual and audio

The state is saved to disk after every step, so a run can stop and carry on later:

* It pauses when it needs something only the user can give (the surgery date) and says exactly
  what to supply. Nothing is looked up or written while it waits.
* It pauses, and can be resumed, when an insurer cannot be reached. A failed lookup is never
  turned into a result. Lookups only read, so repeating them is safe.
* On resume it re-does only what the new evidence affects. The scans are not read again unless a
  file changed, but a new surgery date, a changed insurer data file or a changed input all
  recompute the lookup, the figures and the outputs. A run whose inputs have not changed does nothing.

The state folder (default `.duco_state`) holds the full text of the documents. It is ignored by
git and must stay local.
"""

import argparse
import glob
import hashlib
import json
import os
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

from . import intake
from .handoff import AssumedDate, HandoffOptions
from .insurers import MockInsurerAPI
from .outputs import OutputsBlocked, write_outputs
from .pipeline import lookup_stage, validation_stage

STAGES = ("evidence_review", "insurer_lookup", "financial_validation", "output_generation")
PENDING, RUNNING, DONE, PAUSED, RETRY, FAILED = "pending", "running", "done", "paused", "retry", "failed"
COMPLETE = "complete"
VERSION = 1
LOCK_STALE_SECONDS = 15 * 60

EXIT_COMPLETE, EXIT_FAILED, EXIT_NEEDS_INPUT, EXIT_INSURER_DOWN, EXIT_WARNING = 0, 1, 10, 11, 12


class StateError(Exception):
    """The saved state cannot be used, or another run holds it."""


@dataclass(frozen=True)
class Supply:
    """What the user hands over when resuming."""
    surgery_date: AssumedDate | None = None
    proceed_without_date: bool = False


@dataclass(frozen=True)
class WorkflowStatus:
    status: str  # complete, paused or failed
    stage: str | None  # the stage that is waiting or has failed
    needs: tuple
    notes: tuple
    warnings: tuple
    stages: dict
    result_status: str | None
    fingerprint: str | None
    outputs: str  # none, current or stale
    changed: bool  # False when the run found nothing to do

    @property
    def exit_code(self) -> int:
        if self.status == FAILED:
            return EXIT_FAILED
        if self.status == "paused":
            return EXIT_INSURER_DOWN if any(n["kind"] == "insurer_unavailable" for n in self.needs) else EXIT_NEEDS_INPUT
        return EXIT_WARNING if self.warnings else EXIT_COMPLETE


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _file_digest(path: Path) -> str:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return "missing"


def input_files(directory: Path) -> dict:
    """Every file that could be one of the inputs, by name, with its content hash."""
    found = {}
    if Path(directory).is_dir():
        for name in intake.DOCUMENTS:
            for path in sorted(Path(directory).glob(glob.escape(Path(name).stem) + ".*")):
                if path.is_file():
                    found[path.name] = _file_digest(path)
    return found


def _assumption_record(assumed: AssumedDate | None, supplied_at: str) -> dict | None:
    if assumed is None:
        return None
    return {"day": assumed.day.isoformat(), "window_start": assumed.window_start.isoformat(),
            "window_end": assumed.window_end.isoformat(), "reason": assumed.reason, "supplied_at": supplied_at}


def _assumption_from(record: dict | None) -> AssumedDate | None:
    if not record:
        return None
    return AssumedDate(date.fromisoformat(record["day"]), date.fromisoformat(record["window_start"]),
                       date.fromisoformat(record["window_end"]), record["reason"])


class Workflow:
    def __init__(self, state_dir, api_factory=None, intake_runner=None, synthesizer=None, clock=None):
        self.dir = Path(state_dir)
        self.api_factory = api_factory or MockInsurerAPI.from_file
        self.intake_runner = intake_runner or intake.run
        self.synthesizer = synthesizer
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    # ---- files ----

    @property
    def state_path(self):
        return self.dir / "state.json"

    @property
    def evidence_path(self):
        return self.dir / "evidence.json"

    @property
    def lock_path(self):
        return self.dir / ".lock"

    def _now(self) -> str:
        return self.clock().astimezone(timezone.utc).isoformat(timespec="seconds")

    def _write_json(self, path: Path, value):
        self.dir.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(json.dumps(value, indent=2, sort_keys=True), encoding="utf-8", newline="\n")
        os.replace(temporary, path)

    def _load(self) -> dict:
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise StateError(f"No saved run in {self.dir}. Start one first.") from None
        except (OSError, ValueError) as error:
            raise StateError(f"The saved state in {self.dir} cannot be read ({type(error).__name__}). "
                             "It was left untouched. Start again with --restart if you want to discard it.") from None
        if not isinstance(state, dict) or state.get("version") != VERSION or not isinstance(state.get("stages"), dict):
            raise StateError(f"The saved state in {self.dir} is not in a format this version understands. "
                             "It was left untouched. Start again with --restart if you want to discard it.")
        return state

    def _save(self, state: dict):
        state["updated_at"] = self._now()
        self._write_json(self.state_path, state)

    # ---- locking ----

    def _acquire(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                handle = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                try:
                    age = time.time() - self.lock_path.stat().st_mtime
                except OSError:
                    continue
                if age < LOCK_STALE_SECONDS:
                    raise StateError("Another run is using this state folder. If it crashed, delete "
                                     f"{self.lock_path} and try again.") from None
                self.lock_path.unlink(missing_ok=True)  # a run that died long ago
                continue
            with os.fdopen(handle, "w") as stream:
                stream.write(f"{os.getpid()} {self._now()}\n")
            return
        raise StateError("Could not take the lock on the state folder.")

    def _release(self):
        self.lock_path.unlink(missing_ok=True)

    # ---- starting and resuming ----

    def start(self, directory, *, insurer_data, out, simulate=False, audio=False, supply: Supply | None = None,
              attempts=2, restart=False) -> WorkflowStatus:
        directory, insurer_data, out = Path(directory), Path(insurer_data), Path(out)
        if not directory.is_dir():
            raise StateError(f"The input folder {directory} does not exist.")
        if not insurer_data.is_file():
            raise StateError(f"The insurer data file {insurer_data} does not exist.")
        if attempts < 1:
            raise StateError("attempts must be at least 1.")
        self._acquire()
        try:
            if self.state_path.exists() and not restart:
                raise StateError(f"A run already exists in {self.dir}. Resume it, or start again with --restart.")
            if restart:
                for path in (self.state_path, self.evidence_path):
                    path.unlink(missing_ok=True)
            now = self._now()
            state = {
                "version": VERSION, "created_at": now, "updated_at": now, "status": "running",
                "inputs": {"directory": str(directory.resolve()), "simulate": bool(simulate),
                           "insurer_data": str(insurer_data.resolve()), "out": str(out.resolve()),
                           "audio": bool(audio), "attempts": int(attempts)},
                "supplied": {"surgery_date": None, "proceed_without_date": False},
                "stages": {name: {"status": PENDING, "runs": 0, "note": None} for name in STAGES},
                "needs": [], "notes": [], "warnings": [], "history": [], "chain_digest": None,
                "result": None, "outputs": {"status": "none", "manifest_sha256": None},
            }
            self._apply_supply(state, supply)
            self._log(state, None, "started", f"inputs in {directory}")
            self._save(state)
            return self._advance(state)
        finally:
            self._release()

    def resume(self, supply: Supply | None = None) -> WorkflowStatus:
        self._acquire()
        try:
            state = self._load()
            if state["status"] == "running":
                running = [n for n, s in state["stages"].items() if s["status"] == RUNNING]
                self._log(state, running[0] if running else None, "interrupted",
                          "an earlier run stopped part-way; this stage is run again")
            self._apply_supply(state, supply)
            return self._advance(state)
        finally:
            self._release()

    def status(self) -> WorkflowStatus:
        return self._status(self._load(), changed=False)

    # ---- state helpers ----

    def _log(self, state, stage, event, detail=""):
        state["history"].append({"at": self._now(), "stage": stage, "event": event, "detail": detail})
        del state["history"][:-200]

    def _apply_supply(self, state, supply: Supply | None):
        if supply is None:
            return
        if supply.surgery_date is not None and supply.proceed_without_date:
            raise StateError("Give a surgery date or choose to proceed without one, not both.")
        if supply.surgery_date is not None:
            a = supply.surgery_date
            if not a.window_start <= a.day <= a.window_end:
                raise StateError(f"The surgery date {a.day.isoformat()} must fall inside its window "
                                 f"{a.window_start.isoformat()} to {a.window_end.isoformat()}.")
            state["supplied"] = {"surgery_date": _assumption_record(a, self._now()), "proceed_without_date": False}
            self._log(state, None, "supplied", f"surgery date {a.day.isoformat()} (window {a.window_start.isoformat()} to {a.window_end.isoformat()})")
        elif supply.proceed_without_date:
            state["supplied"] = {"surgery_date": None, "proceed_without_date": True}
            self._log(state, None, "supplied", "continue without a surgery date")

    def _stage(self, state, name):
        return state["stages"][name]

    def _begin(self, state, name):
        stage = self._stage(state, name)
        stage.update(status=RUNNING, started_at=self._now(), note=None)
        stage["runs"] = stage.get("runs", 0) + 1
        state["status"] = "running"
        self._log(state, name, "started")
        self._save(state)

    def _finish(self, state, name, status, note=None):
        stage = self._stage(state, name)
        stage.update(status=status, finished_at=self._now(), note=note)
        self._log(state, name, status, note or "")
        self._save(state)

    def _status(self, state, changed) -> WorkflowStatus:
        failed = [n for n in STAGES if state["stages"][n]["status"] == FAILED]
        waiting = [n for n in STAGES if state["stages"][n]["status"] in (PAUSED, RETRY)]
        result = state.get("result") or {}
        return WorkflowStatus(
            status=state["status"], stage=(failed or waiting or [None])[0], needs=tuple(state["needs"]),
            notes=tuple(state["notes"]), warnings=tuple(state["warnings"]),
            stages={n: state["stages"][n]["status"] for n in STAGES}, result_status=result.get("status"),
            fingerprint=result.get("fingerprint"), outputs=state["outputs"]["status"], changed=changed,
        )

    # ---- the stages ----

    def _evidence(self, state):
        """Stage 1. Reads the inputs, or reuses the saved reading when no input file has changed."""
        inputs = state["inputs"]
        files = input_files(Path(inputs["directory"]))
        digest = _digest({"files": files, "simulate": inputs["simulate"]})
        stage = self._stage(state, "evidence_review")
        if stage["status"] == DONE and stage.get("input_digest") == digest and self.evidence_path.is_file():
            try:
                cached = json.loads(self.evidence_path.read_text(encoding="utf-8"))
                if cached.get("digest") == digest:
                    stage["reused"] = stage.get("reused", 0) + 1
                    self._log(state, "evidence_review", "reused", "no input file has changed")
                    return cached["intake"], digest, False
            except (OSError, ValueError):
                pass  # an unreadable cache is simply read again
        self._begin(state, "evidence_review")
        result = self.intake_runner(Path(inputs["directory"]), inputs["simulate"])
        self._write_json(self.evidence_path, {"digest": digest, "intake": result})
        stage["input_digest"] = digest
        self._finish(state, "evidence_review", DONE, f"intake status: {result.get('status')}")
        return result, digest, True

    @staticmethod
    def _needs_surgery_date(intake_result) -> bool:
        evidence = ((intake_result.get("documents") or {}).get("estimate") or {}).get("evidence") or {}
        return bool(evidence.get("lines")) and evidence.get("service_dates_status") == "unresolved" \
            and not evidence.get("unresolved_dates")

    @staticmethod
    def _states_a_date(intake_result) -> bool:
        evidence = ((intake_result.get("documents") or {}).get("estimate") or {}).get("evidence") or {}
        return evidence.get("service_dates_status") == "resolved"

    def _outputs_intact(self, state) -> bool:
        out = Path(state["inputs"]["out"])
        manifest_path = out / "manifest.json"
        recorded = state["outputs"].get("manifest_sha256")
        if not recorded or _file_digest(manifest_path) != recorded:
            return False
        try:
            files = json.loads(manifest_path.read_text(encoding="utf-8"))["files"]
        except (OSError, ValueError, KeyError):
            return False
        return all(_file_digest(out / name) == info["sha256"] for name, info in files.items())

    def _advance(self, state) -> WorkflowStatus:
        inputs, supplied = state["inputs"], state["supplied"]
        try:
            intake_result, evidence_digest, read_now = self._evidence(state)
        except Exception as error:  # noqa: BLE001 - recorded, never raised as a traceback to the user
            return self._fail(state, "evidence_review", error)

        assumption = _assumption_from(supplied["surgery_date"])
        state["notes"] = []
        if assumption and self._states_a_date(intake_result):
            state["notes"].append("The estimate already states the surgery date, so the date you supplied was not used.")
        if self._needs_surgery_date(intake_result) and not assumption and not supplied["proceed_without_date"]:
            return self._pause_for_date(state, read_now)

        state["needs"] = []
        data_digest = _file_digest(Path(inputs["insurer_data"]))
        chain = _digest({"evidence": evidence_digest, "assumption": supplied["surgery_date"] and {
            k: v for k, v in supplied["surgery_date"].items() if k != "supplied_at"},
            "skip": supplied["proceed_without_date"], "insurer_data": data_digest, "attempts": inputs["attempts"],
            "out": inputs["out"], "audio": inputs["audio"]})
        if state["status"] == COMPLETE and state["chain_digest"] == chain and self._outputs_intact(state):
            self._log(state, None, "unchanged", "nothing has changed since the last complete run")
            self._save(state)
            return self._status(state, changed=False)
        if state["outputs"]["status"] == "current":
            state["outputs"]["status"] = "stale"  # something upstream changed, so the written files may be out of date
            self._log(state, "output_generation", "stale", "an input changed; the outputs will be rewritten")
        for name in STAGES[1:]:
            self._stage(state, name)["status"] = PENDING

        # Stage 2: look up the insurers.
        self._begin(state, "insurer_lookup")
        try:
            api = self.api_factory(Path(inputs["insurer_data"]))
            handoff = lookup_stage(intake_result, api, HandoffOptions(surgery_date=assumption, attempts=inputs["attempts"]))
        except Exception as error:  # noqa: BLE001
            return self._fail(state, "insurer_lookup", error)
        if handoff.lookup_failures:
            return self._pause_for_insurer(state, handoff.lookup_failures)
        self._finish(state, "insurer_lookup", DONE)

        # Stage 3: the figures, then an independent check of them.
        self._begin(state, "financial_validation")
        try:
            result = validation_stage(handoff, intake_result, api)
        except Exception as error:  # noqa: BLE001
            return self._fail(state, "financial_validation", error)
        if not result.validated:
            self._finish(state, "financial_validation", FAILED, "; ".join(result.validation_problems[:3]))
            state.update(status=FAILED)
            self._save(state)
            return self._status(state, changed=True)
        self._finish(state, "financial_validation", DONE, f"{result.status}; figures validated")
        state["result"] = {"status": result.status, "fingerprint": result.digest}

        # Stage 4: write the outputs.
        self._begin(state, "output_generation")
        try:
            manifest = write_outputs(result, Path(inputs["out"]), audio=inputs["audio"], synthesizer=self.synthesizer)
        except OutputsBlocked as error:
            return self._fail(state, "output_generation", error)
        except Exception as error:  # noqa: BLE001
            return self._fail(state, "output_generation", error)
        state["warnings"] = [f"The audio file was not created: {manifest['audio_error']}"] if manifest.get("audio_error") else []
        state["outputs"] = {"status": "current",
                            "manifest_sha256": _file_digest(Path(inputs["out"]) / "manifest.json")}
        state.update(status=COMPLETE, chain_digest=chain, needs=[])
        self._finish(state, "output_generation", DONE, f"{len(manifest['files'])} files written")
        return self._status(state, changed=True)

    def _pause_for_date(self, state, read_now):
        state["needs"] = [{
            "kind": "surgery_date",
            "message": "The estimate states no surgery date, so no policy period or enrollment can be chosen. "
                       "Nothing has been looked up or written.",
            "how": "resume with --surgery-date YYYY-MM-DD --window START:END, or --proceed-without-date to continue with the surgery on hold",
        }]
        self._stage(state, "insurer_lookup").update(status=PAUSED, note="waiting for the surgery date")
        for name in STAGES[2:]:
            self._stage(state, name)["status"] = PENDING
        if state["outputs"]["status"] == "current":
            state["outputs"]["status"] = "stale"
        state["status"] = "paused"
        self._log(state, "insurer_lookup", "paused", "waiting for the surgery date")
        self._save(state)
        return self._status(state, changed=True)

    def _pause_for_insurer(self, state, failures):
        state["needs"] = [{
            "kind": "insurer_unavailable",
            "message": "An insurer lookup failed, so no figure was produced from partial answers: " + "; ".join(failures[:4]),
            "how": "resume once the insurer is reachable. Lookups only read, so repeating them is safe",
        }]
        self._stage(state, "insurer_lookup").update(
            status=RETRY, finished_at=self._now(), note=f"{len(failures)} lookup(s) failed")
        if state["outputs"]["status"] == "current":
            state["outputs"]["status"] = "stale"
        state["status"] = "paused"
        self._log(state, "insurer_lookup", "retry", "; ".join(failures[:4]))
        self._save(state)
        return self._status(state, changed=True)

    def _fail(self, state, stage, error):
        message = f"{type(error).__name__}: {error}"
        self._stage(state, stage).update(status=FAILED, finished_at=self._now(), note=message)
        state["status"] = FAILED
        state["needs"] = []
        if state["outputs"]["status"] == "current":
            state["outputs"]["status"] = "stale"
        self._log(state, stage, "failed", message)
        self._save(state)
        return self._status(state, changed=True)


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------

def _supply_from(parser, args) -> Supply | None:
    if bool(args.surgery_date) != bool(args.window):
        parser.error("--surgery-date and --window must be given together")
    if args.surgery_date and args.proceed_without_date:
        parser.error("give --surgery-date or --proceed-without-date, not both")
    if args.proceed_without_date:
        return Supply(proceed_without_date=True)
    if not args.surgery_date:
        return None
    from .pipeline import _parse_day, _parse_window
    try:
        start, end = _parse_window(args.window)
        day = _parse_day(args.surgery_date, "--surgery-date")
    except ValueError as error:
        parser.exit(1, f"error: {error}\n")
    return Supply(surgery_date=AssumedDate(day, start, end, args.reason))


def _describe(status: WorkflowStatus, state_dir) -> str:
    marks = {DONE: "done", PENDING: "not started", RUNNING: "interrupted", PAUSED: "WAITING", RETRY: "WAITING (retry)", FAILED: "FAILED"}
    out = [f"Workflow {status.status.upper()}" + (f" at {status.stage}" if status.stage else "")]
    out += [f"  {name:21} {marks[state]}" for name, state in status.stages.items()]
    if status.result_status:
        out.append(f"Result: {status.result_status}   outputs: {status.outputs}   reference: {(status.fingerprint or '')[:16]}")
    for need in status.needs:
        out += ["", f"I need: {need['kind'].replace('_', ' ')}", f"  {need['message']}", f"  To continue: {need['how']}"]
    out += [f"Note: {n}" for n in status.notes] + [f"WARNING: {w}" for w in status.warnings]
    if not status.changed and status.status == COMPLETE:
        out.append("Nothing had changed, so nothing was redone.")
    out.append(f"State: {state_dir}")
    return "\n".join(out)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p):
        p.add_argument("--state-dir", type=Path, default=Path(".duco_state"))

    def supply_arguments(p):
        p.add_argument("--surgery-date", metavar="YYYY-MM-DD")
        p.add_argument("--window", metavar="START:END", help="plausible surgery dates, YYYY-MM-DD:YYYY-MM-DD")
        p.add_argument("--reason", default="supplied by the user, not confirmed by any document")
        p.add_argument("--proceed-without-date", action="store_true", help="continue with the surgery on hold")

    start = sub.add_parser("start", help="start a run")
    common(start)
    supply_arguments(start)
    start.add_argument("directory", type=Path)
    start.add_argument("--simulate", action="store_true")
    start.add_argument("--insurer-data", type=Path, default=Path("fixtures/insurer_data.json"))
    start.add_argument("--out", type=Path, default=Path("outputs"))
    start.add_argument("--audio", action="store_true")
    start.add_argument("--attempts", type=int, default=2, help="tries per insurer lookup before the run pauses")
    start.add_argument("--restart", action="store_true", help="discard a saved run in the state folder")
    resume = sub.add_parser("resume", help="continue a paused run")
    common(resume)
    supply_arguments(resume)
    status = sub.add_parser("status", help="show where a run is")
    common(status)
    status.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    flow = Workflow(args.state_dir)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    try:
        if args.command == "start":
            result = flow.start(args.directory, insurer_data=args.insurer_data, out=args.out, simulate=args.simulate,
                                audio=args.audio, supply=_supply_from(parser, args), attempts=args.attempts, restart=args.restart)
        elif args.command == "resume":
            result = flow.resume(_supply_from(parser, args))
        else:
            result = flow.status()
            if args.json:
                print(json.dumps(flow._load(), indent=2, sort_keys=True))
                return result.exit_code
    except StateError as error:
        parser.exit(1, f"error: {error}\n")
    print(_describe(result, args.state_dir))
    return result.exit_code


if __name__ == "__main__":
    sys.exit(main())
