"""Tests for the resumable workflow: pausing, resuming, retrying an insurer, and recalculating."""

import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from support import FIXTURES, R  # noqa: E402
from duco import intake, workflow as wf  # noqa: E402
from duco.handoff import AssumedDate  # noqa: E402
from duco.insurers import InsurerError, InsurerTimeout, MockInsurerAPI  # noqa: E402
from duco.workflow import (  # noqa: E402
    COMPLETE, DONE, FAILED, PAUSED, PENDING, RETRY, STAGES, StateError, Supply, Workflow,
)

ROOT = Path(__file__).resolve().parent.parent
DATA_PATH = FIXTURES / "insurer_data.json"
SIDECARS = {"invoice": "priya_pt_invoice.png.txt", "mri": "aarav_mri_report.pdf.txt",
            "estimate": "surgeon_estimate.jpg.txt", "transcript": "user_query.txt"}
DATE = AssumedDate(date(2026, 12, 15), date(2026, 12, 1), date(2026, 12, 31), "supplied in the test")
SUPPLY = Supply(surgery_date=DATE)


class Counting:
    """Counts how often each expensive step runs, and can make the insurer misbehave."""

    def __init__(self, data_path=DATA_PATH):
        self.intake_calls = 0
        self.api_builds = 0
        self.apis = []
        self.faults = []  # (method, error, times, when)
        self.data_path = data_path

    def intake_runner(self, directory, simulate):
        self.intake_calls += 1
        return intake.run(directory, simulate)

    def api_factory(self, path):
        """A fresh insurer connection each time, as in real life. An outage is a shared budget of failed
        calls, not something that restarts with each new connection, so the insurer does recover."""
        self.api_builds += 1
        api = MockInsurerAPI.from_file(path)
        for fault in self.faults:
            method, error, budget, when = fault

            def match(args, budget=budget, when=when):
                if budget["left"] > 0 and when(args):
                    budget["left"] -= 1
                    return True
                return False
            api.inject_fault(method, error, times=10 ** 9, when=match)
        self.apis.append(api)
        return api


class Base(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        self.inputs = self.root / "inputs"
        self.inputs.mkdir()
        for name in SIDECARS.values():
            shutil.copy(FIXTURES / name, self.inputs / name)
        self.state = self.root / "state"
        self.out = self.root / "out"
        self.data = self.root / "insurer_data.json"
        shutil.copy(DATA_PATH, self.data)
        self.counter = Counting()
        self.now = datetime(2026, 11, 24, 10, 0, tzinfo=timezone.utc)
        self.flow = self.make_flow()

    def make_flow(self):
        return Workflow(self.state, api_factory=self.counter.api_factory, intake_runner=self.counter.intake_runner,
                        synthesizer=self.synth, clock=lambda: self.now)

    def synth(self, script, path):
        path.write_bytes(b"RIFF" + b"x" * 2000)
        return path

    def start(self, supply=None, **kw):
        kw.setdefault("simulate", True)
        return self.flow.start(self.inputs, insurer_data=self.data, out=self.out, supply=supply, **kw)

    def manifest(self):
        return json.loads((self.out / "manifest.json").read_text(encoding="utf-8"))

    def saved(self):
        return json.loads((self.state / "state.json").read_text(encoding="utf-8"))

    def edit_data(self, mutate):
        data = json.loads(self.data.read_text(encoding="utf-8"))
        mutate(data)
        self.data.write_text(json.dumps(data), encoding="utf-8")


class PauseAndResumeTests(Base):
    def test_it_pauses_for_a_missing_surgery_date_and_says_what_to_supply(self):
        status = self.start()
        self.assertEqual((status.status, status.stage), ("paused", "insurer_lookup"))
        self.assertEqual(status.stages, {"evidence_review": DONE, "insurer_lookup": PAUSED,
                                         "financial_validation": PENDING, "output_generation": PENDING})
        self.assertEqual([n["kind"] for n in status.needs], ["surgery_date"])
        self.assertIn("--surgery-date", status.needs[0]["how"])
        self.assertIn("--window", status.needs[0]["how"])
        self.assertIn("--proceed-without-date", status.needs[0]["how"])
        self.assertEqual(status.exit_code, wf.EXIT_NEEDS_INPUT)

    def test_while_paused_nothing_is_looked_up_or_written(self):
        self.start()
        self.assertEqual(self.counter.api_builds, 0)
        self.assertFalse(self.out.exists())
        self.assertEqual(self.counter.intake_calls, 1)

    def test_resuming_with_the_date_finishes_the_run(self):
        self.start()
        status = self.flow.resume(SUPPLY)
        self.assertEqual((status.status, status.result_status, status.outputs), (COMPLETE, "conditional_estimate", "current"))
        self.assertEqual(set(status.stages.values()), {DONE})
        self.assertEqual(status.needs, ())
        self.assertEqual(status.exit_code, wf.EXIT_COMPLETE)
        self.assertEqual(set(self.manifest()["files"]) >= {"response.md", "payment_breakdown.md", "cost_flow.svg"}, True)

    def test_resuming_does_not_read_the_documents_again(self):
        self.start()
        self.flow.resume(SUPPLY)
        self.assertEqual(self.counter.intake_calls, 1)  # read once, reused on resume
        self.assertEqual(self.saved()["stages"]["evidence_review"]["reused"], 1)

    def test_the_resumed_figures_match_a_run_given_the_date_from_the_start(self):
        self.start()
        self.flow.resume(SUPPLY)
        paused_then_resumed = self.manifest()["fingerprint"]
        other = Workflow(self.root / "state2", api_factory=self.counter.api_factory, intake_runner=self.counter.intake_runner,
                         synthesizer=self.synth, clock=lambda: self.now)
        other.start(self.inputs, insurer_data=self.data, out=self.root / "out2", simulate=True, supply=SUPPLY)
        self.assertEqual(paused_then_resumed, json.loads((self.root / "out2" / "manifest.json").read_text(encoding="utf-8"))["fingerprint"])

    def test_the_resumed_outputs_have_the_baseline_figures(self):
        self.start()
        self.flow.resume(SUPPLY)
        text = (self.out / "payment_breakdown.md").read_text(encoding="utf-8")
        self.assertIn("**you pay ₹19,000**", text)
        self.assertIn("**you pay ₹3,100**", text)

    def test_the_supplied_date_is_recorded_with_when_it_was_given(self):
        self.start()
        self.flow.resume(SUPPLY)
        record = self.saved()["supplied"]["surgery_date"]
        self.assertEqual((record["day"], record["window_start"], record["window_end"]), ("2026-12-15", "2026-12-01", "2026-12-31"))
        self.assertEqual(record["supplied_at"], "2026-11-24T10:00:00+00:00")

    def test_a_date_that_cannot_work_is_refused_before_anything_changes(self):
        self.start()
        before = self.saved()["supplied"]
        for bad in (AssumedDate(date(2027, 1, 5), date(2026, 12, 1), date(2026, 12, 31), "x"),
                    AssumedDate(date(2026, 12, 15), date(2026, 12, 31), date(2026, 12, 1), "x")):
            with self.assertRaises(StateError):
                self.flow.resume(Supply(surgery_date=bad))
        self.assertEqual(self.saved()["supplied"], before)

    def test_resuming_with_a_window_that_crosses_an_enrollment_change_holds_the_surgery(self):
        self.edit_data(lambda d: [r.update(end="2026-12-20") for r in d["enrollments"] if r["member"] == "MBR-1001" and r["plan"] == "B"])
        self.start()
        status = self.flow.resume(SUPPLY)
        self.assertEqual((status.status, status.result_status), (COMPLETE, "hold"))
        self.assertIn("plausible service-date window", (self.out / "response.md").read_text(encoding="utf-8"))
        self.assertNotIn("₹2,48,000", (self.out / "payment_breakdown.md").read_text(encoding="utf-8"))

    def test_the_user_can_choose_to_continue_without_a_date(self):
        self.start()
        status = self.flow.resume(Supply(proceed_without_date=True))
        self.assertEqual((status.status, status.result_status), (COMPLETE, "hold"))
        text = (self.out / "response.md").read_text(encoding="utf-8")
        self.assertIn("ON HOLD", text)
        self.assertIn("no surgery date", text)
        self.assertIn("₹3,100", text)
        self.assertNotIn("₹19,000", text)

    def test_supplying_a_date_and_choosing_to_continue_without_one_is_refused(self):
        self.start()
        with self.assertRaises(StateError):
            self.flow.resume(Supply(surgery_date=DATE, proceed_without_date=True))

    def test_resuming_without_supplying_anything_keeps_waiting(self):
        self.start()
        again = self.flow.resume()
        self.assertEqual((again.status, [n["kind"] for n in again.needs]), ("paused", ["surgery_date"]))
        self.assertEqual(self.counter.intake_calls, 1)
        self.assertFalse(self.out.exists())

    def test_a_date_given_at_the_start_means_no_pause(self):
        status = self.start(SUPPLY)
        self.assertEqual((status.status, status.result_status), (COMPLETE, "conditional_estimate"))

    def test_a_date_stated_on_the_estimate_needs_no_pause_and_wins_over_a_supplied_one(self):
        text = (self.inputs / SIDECARS["estimate"]).read_text(encoding="utf-8") + "Surgery date: 2026-12-20\n"
        (self.inputs / SIDECARS["estimate"]).write_text(text, encoding="utf-8")
        status = self.start()
        self.assertEqual(status.status, COMPLETE)
        again = Workflow(self.root / "s2", api_factory=self.counter.api_factory, intake_runner=self.counter.intake_runner,
                         synthesizer=self.synth, clock=lambda: self.now)
        status = again.start(self.inputs, insurer_data=self.data, out=self.root / "o2", simulate=True, supply=SUPPLY)
        self.assertTrue(any("already states the surgery date" in n for n in status.notes))
        self.assertIn("20 December 2026", (self.root / "o2" / "payment_breakdown.md").read_text(encoding="utf-8"))


class InsurerRetryTests(Base):
    def outage(self, times, method="benefit", when=lambda a: a == ("A", "29888"), error=None):
        """The next `times` matching calls fail, across every connection."""
        self.counter.faults.append((method, error or InsurerTimeout("slow"), {"left": times}, when))

    def test_one_timeout_is_retried_inside_the_lookup_and_the_run_completes(self):
        self.outage(1)
        status = self.start(SUPPLY)
        self.assertEqual((status.status, status.result_status), (COMPLETE, "conditional_estimate"))
        self.assertEqual(sum(1 for m, a in self.counter.apis[0].calls if m == "benefit" and a == ("A", "29888")), 2)

    def test_a_longer_outage_pauses_the_run_for_a_retry_and_produces_nothing(self):
        self.outage(2)
        status = self.start(SUPPLY)
        self.assertEqual((status.status, status.stage), ("paused", "insurer_lookup"))
        self.assertEqual(status.stages["insurer_lookup"], RETRY)
        self.assertEqual([n["kind"] for n in status.needs], ["insurer_unavailable"])
        self.assertIn("benefit lookup for plan A, code 29888", status.needs[0]["message"])
        self.assertEqual(status.exit_code, wf.EXIT_INSURER_DOWN)
        self.assertEqual(status.stages["financial_validation"], PENDING)
        self.assertFalse(self.out.exists())  # no figure was made from partial answers

    def test_resuming_after_the_insurer_recovers_completes_the_run(self):
        self.outage(2)
        self.start(SUPPLY)
        status = self.flow.resume()
        self.assertEqual((status.status, status.result_status), (COMPLETE, "conditional_estimate"))
        self.assertEqual(status.needs, ())
        self.assertEqual(self.saved()["stages"]["insurer_lookup"]["runs"], 2)

    def test_the_retry_gives_the_same_figures_as_a_run_with_no_outage(self):
        self.outage(2)
        self.start(SUPPLY)
        self.flow.resume()
        retried = self.manifest()["fingerprint"]
        clean = Workflow(self.root / "clean", api_factory=Counting().api_factory, intake_runner=self.counter.intake_runner,
                         synthesizer=self.synth, clock=lambda: self.now)
        clean.start(self.inputs, insurer_data=self.data, out=self.root / "clean_out", simulate=True, supply=SUPPLY)
        self.assertEqual(retried, json.loads((self.root / "clean_out" / "manifest.json").read_text(encoding="utf-8"))["fingerprint"])

    def test_the_documents_are_not_read_again_for_a_retry(self):
        self.outage(2)
        self.start(SUPPLY)
        self.flow.resume()
        self.assertEqual(self.counter.intake_calls, 1)

    def test_an_outage_that_lasts_through_several_resumes_never_produces_output(self):
        self.outage(6)
        self.start(SUPPLY)
        for _ in range(2):
            self.assertEqual(self.flow.resume().status, "paused")
            self.assertFalse(self.out.exists())
        self.assertEqual(self.flow.resume().status, COMPLETE)

    def test_a_hard_insurer_error_also_pauses_and_is_not_hammered(self):
        self.outage(5, error=InsurerError("denied"))
        status = self.start(SUPPLY)
        self.assertEqual(status.status, "paused")
        calls = [a for m, a in self.counter.apis[0].calls if m == "benefit" and a == ("A", "29888")]
        self.assertEqual(len(calls), 1)  # a hard error is not retried

    def test_a_member_directory_outage_pauses_rather_than_holding_the_claim(self):
        self.outage(9, method="find_members", when=lambda a: a == ("Priya Sen",))
        status = self.start(SUPPLY)
        self.assertEqual((status.status, [n["kind"] for n in status.needs]), ("paused", ["insurer_unavailable"]))
        self.assertFalse(self.out.exists())

    def test_old_outputs_are_marked_stale_when_a_later_lookup_fails(self):
        self.start(SUPPLY)
        self.assertEqual(self.saved()["outputs"]["status"], "current")
        self.edit_data(lambda d: d["terms"][0].update(deductible_remaining="1000"))
        self.outage(2)
        self.counter.apis.clear()
        status = self.flow.resume()
        self.assertEqual((status.status, status.outputs), ("paused", "stale"))
        self.assertTrue((self.out / "manifest.json").is_file())  # the earlier files are left in place, labelled stale

    def test_resuming_after_the_outage_rewrites_the_stale_outputs(self):
        self.start(SUPPLY)
        old = self.manifest()["fingerprint"]
        self.edit_data(lambda d: [r.update(deductible_remaining="0") for r in d["terms"] if r["member"] == "MBR-1001" and r["plan"] == "B"])
        self.outage(2)
        self.flow.resume()
        status = self.flow.resume()
        self.assertEqual((status.status, status.outputs), (COMPLETE, "current"))
        self.assertNotEqual(self.manifest()["fingerprint"], old)


class RecalculationTests(Base):
    def test_a_new_surgery_date_recomputes_the_figures_without_rereading_the_documents(self):
        self.start(SUPPLY)
        first = self.manifest()["fingerprint"]
        later = AssumedDate(date(2026, 12, 20), date(2026, 12, 10), date(2026, 12, 31), "a later date")
        status = self.flow.resume(Supply(surgery_date=later))
        self.assertTrue(status.changed)
        self.assertNotEqual(self.manifest()["fingerprint"], first)
        self.assertIn("20 December 2026", (self.out / "payment_breakdown.md").read_text(encoding="utf-8"))
        self.assertNotIn("15 December 2026", (self.out / "payment_breakdown.md").read_text(encoding="utf-8"))
        self.assertEqual(self.counter.intake_calls, 1)
        self.assertEqual(self.saved()["stages"]["financial_validation"]["runs"], 2)
        self.assertEqual(self.saved()["stages"]["output_generation"]["runs"], 2)

    def test_a_new_date_that_changes_the_plan_order_changes_the_answer(self):
        def ends(data):
            row = next(r for r in data["enrollments"] if r["member"] == "MBR-1001" and r["plan"] == "B")
            row["end"] = "2026-12-31"
        self.edit_data(ends)
        self.start(SUPPLY)
        shifted = AssumedDate(date(2027, 1, 10), date(2027, 1, 5), date(2027, 1, 20), "next year")
        self.edit_data(lambda d: [d["terms"].append(dict(t, period_start="2027-01-01", period_end="2027-12-31"))
                                  for t in list(d["terms"]) if t["member"] == "MBR-1001"])
        before = (self.out / "response.md").read_text(encoding="utf-8")
        self.assertIn("Insurer2 (Plan B) pays first and Insurer1 (Plan A) pays second", before)
        status = self.flow.resume(Supply(surgery_date=shifted))
        self.assertEqual(status.result_status, "conditional_estimate")
        after = (self.out / "response.md").read_text(encoding="utf-8")
        # By January the employee plan has ended, so the dependent plan is the only one and it pays.
        self.assertIn("For Aarav Sen's CPT 29888 and CPT 29881, Insurer1 (Plan A) is the only plan, so it pays.", after)
        self.assertNotIn("Insurer2 (Plan B) pays first", after.split("## What you may owe")[0].split("Aarav Sen's CPT")[1])

    def test_a_changed_insurer_data_file_recomputes_the_figures(self):
        self.start(SUPPLY)
        first = self.manifest()["fingerprint"]
        self.edit_data(lambda d: [r.update(deductible_remaining="0") for r in d["terms"] if r["member"] == "MBR-1001" and r["plan"] == "B"])
        status = self.flow.resume()
        self.assertTrue(status.changed)
        self.assertNotEqual(self.manifest()["fingerprint"], first)
        self.assertIn("**you pay ₹17,400**", (self.out / "payment_breakdown.md").read_text(encoding="utf-8"))
        self.assertEqual(self.counter.intake_calls, 1)

    def test_a_changed_input_document_is_read_again_and_everything_after_it_recomputed(self):
        self.start(SUPPLY)
        first = self.manifest()["fingerprint"]
        invoice = self.inputs / SIDECARS["invoice"]
        invoice.write_text(invoice.read_text(encoding="utf-8").replace("INR 30,000", "INR 40,000"), encoding="utf-8")
        status = self.flow.resume()
        self.assertTrue(status.changed)
        self.assertEqual(self.counter.intake_calls, 2)
        self.assertNotEqual(self.manifest()["fingerprint"], first)
        self.assertIn("₹40,000", (self.out / "payment_breakdown.md").read_text(encoding="utf-8"))

    def test_an_unchanged_complete_run_does_nothing_on_resume(self):
        self.start(SUPPLY)
        first = self.manifest()
        before = self.saved()["stages"]
        status = self.flow.resume()
        self.assertFalse(status.changed)
        self.assertEqual(self.manifest(), first)
        self.assertEqual({n: s["runs"] for n, s in self.saved()["stages"].items()}, {n: s["runs"] for n, s in before.items()})
        self.assertEqual((self.counter.intake_calls, self.counter.api_builds), (1, 1))

    def test_deleted_or_edited_output_files_are_rewritten(self):
        self.start(SUPPLY)
        (self.out / "response.md").write_text("tampered", encoding="utf-8")
        status = self.flow.resume()
        self.assertTrue(status.changed)
        self.assertIn("Response to your message", (self.out / "response.md").read_text(encoding="utf-8"))
        (self.out / "manifest.json").unlink()
        self.assertTrue(self.flow.resume().changed)
        self.assertTrue((self.out / "manifest.json").is_file())

    def test_an_added_sibling_file_counts_as_a_change(self):
        self.start(SUPPLY)
        (self.inputs / "priya_pt_invoice.docx").write_bytes(b"PK")
        status = self.flow.resume()
        self.assertTrue(status.changed)
        self.assertEqual(self.counter.intake_calls, 2)

    def test_the_audio_flag_is_part_of_what_a_run_depends_on(self):
        self.start(SUPPLY)
        self.assertFalse((self.out / "briefing.wav").exists())
        state = self.saved()
        state["inputs"]["audio"] = True
        (self.state / "state.json").write_text(json.dumps(state), encoding="utf-8")
        self.assertTrue(self.flow.resume().changed)
        self.assertTrue((self.out / "briefing.wav").is_file())


class StateSafetyTests(Base):
    def test_every_step_is_saved_before_the_next_begins(self):
        seen = []
        real = Workflow._save

        def spy(flow, state):
            real(flow, state)
            seen.append(json.loads((self.state / "state.json").read_text(encoding="utf-8"))["stages"])
        with mock.patch.object(Workflow, "_save", spy):
            self.start(SUPPLY)
        running = [n for snapshot in seen for n in STAGES if snapshot[n]["status"] == "running"]
        self.assertEqual(list(dict.fromkeys(running)), list(STAGES))  # each stage was saved as running, in order
        for index, snapshot in enumerate(seen):
            # a later stage is never saved as started while an earlier one is still unfinished
            started = [n for n in STAGES if snapshot[n]["status"] in ("running", "done")]
            for name in started:
                before = STAGES[:STAGES.index(name)]
                self.assertTrue(all(snapshot[b]["status"] == "done" for b in before), (index, name, snapshot))

    def test_a_crash_part_way_is_resumed_from_that_stage(self):
        class Crash(BaseException):
            pass
        real = wf.validation_stage

        def crash(*args, **kwargs):
            raise Crash()
        with mock.patch.object(wf, "validation_stage", crash):
            with self.assertRaises(Crash):
                self.start(SUPPLY)
        saved = self.saved()
        self.assertEqual((saved["status"], saved["stages"]["financial_validation"]["status"]), ("running", "running"))
        self.assertEqual(saved["stages"]["insurer_lookup"]["status"], DONE)
        self.assertFalse((self.state / ".lock").exists())  # the lock is always released
        status = self.flow.resume()
        self.assertEqual(status.status, COMPLETE)
        self.assertEqual(self.counter.intake_calls, 1)
        self.assertTrue(any(h["event"] == "interrupted" for h in self.saved()["history"]))

    def test_a_state_file_is_never_left_half_written(self):
        self.start(SUPPLY)
        self.assertFalse(list(self.state.glob("*.tmp")))
        json.loads((self.state / "state.json").read_text(encoding="utf-8"))

    def test_state_is_replaced_in_one_step_so_a_failed_write_leaves_the_old_state_intact(self):
        self.start()
        before = (self.state / "state.json").read_bytes()
        with mock.patch.object(wf.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.flow.resume(SUPPLY)
        self.assertEqual((self.state / "state.json").read_bytes(), before)
        json.loads(before.decode("utf-8"))
        self.assertEqual(self.flow.resume(SUPPLY).status, COMPLETE)  # and the run can still be carried on afterwards

    def test_a_crash_while_rewriting_marks_the_earlier_outputs_stale(self):
        class Crash(BaseException):
            pass
        self.start(SUPPLY)
        self.assertEqual(self.saved()["outputs"]["status"], "current")
        self.edit_data(lambda d: [r.update(deductible_remaining="0") for r in d["terms"] if r["member"] == "MBR-1001" and r["plan"] == "B"])

        def crash(*args, **kwargs):
            raise Crash()
        with mock.patch.object(wf, "validation_stage", crash):
            with self.assertRaises(Crash):
                self.flow.resume()
        saved = self.saved()
        self.assertEqual(saved["outputs"]["status"], "stale")  # the files on disk no longer match the inputs
        self.assertTrue(any(h["event"] == "stale" for h in saved["history"]))
        self.assertEqual(self.flow.resume().outputs, "current")

    def test_a_corrupt_state_file_is_reported_and_left_alone(self):
        self.start(SUPPLY)
        (self.state / "state.json").write_text("{broken", encoding="utf-8")
        with self.assertRaisesRegex(StateError, "cannot be read"):
            self.flow.resume()
        self.assertEqual((self.state / "state.json").read_text(encoding="utf-8"), "{broken")

    def test_state_from_another_version_is_refused(self):
        self.start(SUPPLY)
        state = self.saved()
        state["version"] = 99
        (self.state / "state.json").write_text(json.dumps(state), encoding="utf-8")
        with self.assertRaisesRegex(StateError, "not in a format"):
            self.flow.resume()

    def test_resuming_with_no_saved_run_says_so(self):
        with self.assertRaisesRegex(StateError, "No saved run"):
            Workflow(self.root / "nothing").resume()
        with self.assertRaisesRegex(StateError, "No saved run"):
            Workflow(self.root / "nothing").status()

    def test_starting_over_an_existing_run_needs_restart(self):
        self.start(SUPPLY)
        with self.assertRaisesRegex(StateError, "already exists"):
            self.start(SUPPLY)
        self.start(SUPPLY, restart=True)
        self.assertEqual(self.counter.intake_calls, 2)

    def test_a_second_run_cannot_use_the_state_at_the_same_time(self):
        self.start()
        (self.state / ".lock").write_text("12345", encoding="utf-8")
        with self.assertRaisesRegex(StateError, "Another run is using"):
            self.flow.resume(SUPPLY)
        self.assertEqual(self.saved()["status"], "paused")

    def test_a_stale_lock_from_a_dead_run_is_cleared(self):
        self.start()
        lock = self.state / ".lock"
        lock.write_text("12345", encoding="utf-8")
        old = datetime.now().timestamp() - wf.LOCK_STALE_SECONDS - 60
        os.utime(lock, (old, old))
        self.assertEqual(self.flow.resume(SUPPLY).status, COMPLETE)
        self.assertFalse(lock.exists())

    def test_two_resumes_racing_do_not_both_run(self):
        self.start()
        results, errors = [], []

        def go():
            try:
                results.append(Workflow(self.state, api_factory=self.counter.api_factory, intake_runner=self.counter.intake_runner,
                                        synthesizer=self.synth).resume(SUPPLY))
            except StateError as error:
                errors.append(str(error))
        threads = [threading.Thread(target=go) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertGreaterEqual(len(results), 1)
        self.assertTrue(all(r.status == COMPLETE for r in results))
        self.assertTrue(all("Another run" in e for e in errors))
        self.assertFalse((self.state / ".lock").exists())
        self.assertEqual(self.saved()["status"], COMPLETE)

    def test_missing_inputs_are_refused_before_a_state_is_created(self):
        with self.assertRaisesRegex(StateError, "does not exist"):
            self.flow.start(self.root / "nope", insurer_data=self.data, out=self.out)
        with self.assertRaisesRegex(StateError, "insurer data"):
            self.flow.start(self.inputs, insurer_data=self.root / "nope.json", out=self.out)
        with self.assertRaisesRegex(StateError, "attempts"):
            self.start(attempts=0)
        self.assertFalse(self.state.exists())

    def test_an_unexpected_error_in_a_stage_fails_the_run_cleanly(self):
        with mock.patch.object(wf, "lookup_stage", side_effect=RuntimeError("boom")):
            status = self.start(SUPPLY)
        self.assertEqual((status.status, status.stage), (FAILED, "insurer_lookup"))
        self.assertEqual(status.exit_code, wf.EXIT_FAILED)
        self.assertIn("RuntimeError: boom", self.saved()["stages"]["insurer_lookup"]["note"])
        self.assertFalse(self.out.exists())
        self.assertEqual(self.flow.resume().status, COMPLETE)  # and it can be tried again

    def test_a_failed_validation_fails_the_run_and_writes_nothing(self):
        real = wf.validation_stage

        def broken(handoff, intake_result, api):
            from dataclasses import replace
            result = real(handoff, intake_result, api)
            return replace(result, validation_problems=("a figure differs",))
        with mock.patch.object(wf, "validation_stage", broken):
            status = self.start(SUPPLY)
        self.assertEqual((status.status, status.stage), (FAILED, "financial_validation"))
        self.assertFalse(self.out.exists())

    def test_the_history_records_what_happened(self):
        self.start()
        self.flow.resume(SUPPLY)
        events = [(h["stage"], h["event"]) for h in self.saved()["history"]]
        self.assertIn(("insurer_lookup", "paused"), events)
        self.assertIn((None, "supplied"), events)
        self.assertEqual(events[-1], ("output_generation", "done"))

    def test_the_state_can_be_inspected_without_changing_it(self):
        self.start()
        before = (self.state / "state.json").read_bytes()
        status = self.flow.status()
        self.assertEqual((status.status, status.stage), ("paused", "insurer_lookup"))
        self.assertEqual((self.state / "state.json").read_bytes(), before)

    def test_the_cached_evidence_is_reused_even_if_its_file_is_damaged_it_is_just_read_again(self):
        self.start()
        (self.state / "evidence.json").write_text("{nope", encoding="utf-8")
        self.flow.resume(SUPPLY)
        self.assertEqual(self.counter.intake_calls, 2)


class AudioWarningTests(Base):
    def test_a_missing_speech_engine_is_a_warning_not_a_failure(self):
        from duco.outputs import AudioUnavailable

        def unavailable(script, path):
            raise AudioUnavailable("no speech engine")
        self.synth = unavailable
        self.flow = self.make_flow()
        status = self.start(SUPPLY, audio=True)
        self.assertEqual(status.status, COMPLETE)
        self.assertEqual(status.warnings, ("The audio file was not created: no speech engine",))
        self.assertEqual(status.exit_code, wf.EXIT_WARNING)
        self.assertTrue((self.out / "payment_breakdown.md").is_file())

    def test_the_audio_is_written_when_it_works(self):
        status = self.start(SUPPLY, audio=True)
        self.assertEqual(status.warnings, ())
        self.assertIn("briefing.wav", self.manifest()["files"])


class CliTests(Base):
    def cli(self, *args):
        return subprocess.run([sys.executable, "-m", "duco.workflow", *args], cwd=ROOT, capture_output=True, text=True,
                              encoding="utf-8", env=dict(os.environ, PYTHONIOENCODING="utf-8"))

    def args(self, *extra):
        return ["start", str(self.inputs), "--simulate", "--state-dir", str(self.state), "--insurer-data", str(self.data),
                "--out", str(self.out), *extra]

    def test_pause_resume_and_status_from_the_command_line(self):
        done = self.cli(*self.args())
        self.assertEqual(done.returncode, 10, done.stderr)
        self.assertIn("Workflow PAUSED at insurer_lookup", done.stdout)
        self.assertIn("I need: surgery date", done.stdout)
        shown = self.cli("status", "--state-dir", str(self.state))
        self.assertEqual(shown.returncode, 10)
        done = self.cli("resume", "--state-dir", str(self.state), "--surgery-date", "2026-12-15", "--window", "2026-12-01:2026-12-31")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("Workflow COMPLETE", done.stdout)
        self.assertIn("conditional_estimate", done.stdout)
        again = self.cli("resume", "--state-dir", str(self.state))
        self.assertIn("Nothing had changed, so nothing was redone.", again.stdout)

    def test_proceed_without_a_date_from_the_command_line(self):
        self.cli(*self.args())
        done = self.cli("resume", "--state-dir", str(self.state), "--proceed-without-date")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("Result: hold", done.stdout)

    def test_bad_arguments_give_a_message_not_a_traceback(self):
        self.cli(*self.args())
        cases = [
            ["resume", "--state-dir", str(self.state), "--surgery-date", "soon", "--window", "a:b"],
            ["resume", "--state-dir", str(self.state), "--surgery-date", "2026-12-15"],
            ["resume", "--state-dir", str(self.state), "--surgery-date", "2026-12-15", "--window", "2026-12-01:2026-12-31", "--proceed-without-date"],
            ["resume", "--state-dir", str(self.root / "none")],
            ["start", str(self.inputs), "--simulate", "--state-dir", str(self.state)],
        ]
        for args in cases:
            done = self.cli(*args)
            self.assertNotEqual(done.returncode, 0, args)
            self.assertNotIn("Traceback", done.stderr, args)
            self.assertTrue(done.stderr.strip(), args)

    def test_the_default_state_folder_is_ignored_by_git(self):
        self.assertIn(".duco_state/", (ROOT / ".gitignore").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
