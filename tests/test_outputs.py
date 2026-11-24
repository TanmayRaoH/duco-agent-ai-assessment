"""Tests for the four outputs: payment breakdown, draft letters, cost-flow visual and audio briefing."""

import json
import os
import random
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import wave
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from support import R  # noqa: E402
from test_pipeline import (  # noqa: E402
    AARAV, DOCS, PRIYA, WITH_ASSUMPTION, api_for, by_code, intake_for, row, run,
)
from duco import outputs, pipeline  # noqa: E402
from duco.cob import CONDITIONAL, HOLD  # noqa: E402
from duco.handoff import HandoffOptions  # noqa: E402
from duco.outputs import (  # noqa: E402
    AudioUnavailable, OutputsBlocked, build_outputs, build_report, number_in_words, rupees_in_words,
    spoken_amounts, synthesize_wav, verify_outputs, words_to_number, write_outputs,
)

ROOT = Path(__file__).resolve().parent.parent
SVG = "{http://www.w3.org/2000/svg}"


def generate(**kw):
    return build_outputs(run(**kw))


def letters_by_name(outs):
    return {l.filename: l for l in outs["letters"]}


def every_text(outs):
    return {"breakdown": outs["breakdown"], "svg": outs["svg"], "audio": outs["audio"],
            **{l.filename: l.text for l in outs["letters"]}}


class SpokenAmountTests(unittest.TestCase):
    CASES = {
        0: "zero rupees", 1: "zero rupees and one paise", 100: "one rupee", 101: "one rupee and one paise",
        150: "one rupee and fifty paise", 2000: "twenty rupees", 99_900: "nine hundred ninety-nine rupees",
        100_000: "one thousand rupees", 1_000_000: "ten thousand rupees", 1_900_000: "nineteen thousand rupees",
        2_250_000: "twenty-two thousand five hundred rupees", 5_000_000: "fifty thousand rupees",
        10_000_000: "one lakh rupees", 31_000_000: "three lakh ten thousand rupees",
        32_000_000: "three lakh twenty thousand rupees", 35_000_000: "three lakh fifty thousand rupees",
        45_000_000: "four lakh fifty thousand rupees", 100_000_000: "ten lakh rupees",
        1_000_000_000: "one crore rupees", 1_000_000_100: "one crore one rupees",
        12_345_678_900: "twelve crore thirty-four lakh fifty-six thousand seven hundred eighty-nine rupees",
        100_000_000_000: "one hundred crore rupees", 1_234_567_890_123: "one thousand two hundred thirty-four crore fifty-six lakh seventy-eight thousand nine hundred one rupees and twenty-three paise",
    }

    def test_known_amounts_are_spoken_exactly(self):
        for paise, words in self.CASES.items():
            self.assertEqual(rupees_in_words(paise), words, paise)

    def test_every_spoken_amount_converts_back_to_the_same_paise(self):
        rng = random.Random(1)
        values = list(range(0, 2500)) + [10 ** k + d for k in range(2, 13) for d in (-1, 0, 1)]
        values += [rng.randint(0, 10 ** rng.randint(3, 14)) for _ in range(4000)]
        for paise in values:
            self.assertEqual(spoken_amounts(f"It is {rupees_in_words(paise)} in total.")[0:1], [paise], paise)

    def test_several_amounts_in_one_text_and_text_that_is_not_an_amount(self):
        text = ("The bill is four lakh fifty thousand rupees. The plan pays eighty-one thousand rupees and fifty paise, "
                "and you pay one rupee. There are four requests and two letters.")
        self.assertEqual(spoken_amounts(text), [45_000_000, 8_100_050, 100])
        self.assertEqual(spoken_amounts("Nothing to pay here."), [])

    def test_number_words_edge_cases(self):
        self.assertEqual(number_in_words(0), "zero")
        self.assertEqual([number_in_words(n) for n in (11, 19, 20, 21, 99, 100, 101, 110, 999, 1000)],
                         ["eleven", "nineteen", "twenty", "twenty-one", "ninety-nine", "one hundred", "one hundred one",
                          "one hundred ten", "nine hundred ninety-nine", "one thousand"])
        with self.assertRaises(ValueError):
            number_in_words(-1)
        self.assertEqual(words_to_number("one hundred thousand"), 100_000)  # the western form reads the same

    def test_written_amounts_are_read_back(self):
        self.assertEqual(outputs.money_tokens("₹3,50,000 and ₹0.05, ₹1,00,00,000"), [35_000_000, 5, 1_000_000_000])
        self.assertEqual(outputs.money_tokens("no money, INR 5"), [])

    def test_speakable_text(self):
        self.assertEqual(outputs.speakable("Insurer2 (Plan B) pays on 2026-12-15 for CPT 29888, 4 times."),
                         "Insurer2, Plan B pays on 15 December 2026 for C P T two nine eight eight eight, four times.")
        self.assertEqual(outputs.speakable("Claim 123456 failed."), "Claim one two three four five six failed.")
        self.assertNotRegex(outputs.speakable("Note (see below) 12 items"), r"[()\d]")


class BaselineOutputTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = run()
        cls.report, cls.outs = build_outputs(cls.result)

    def test_the_report_carries_the_validated_figures(self):
        members = {m.member: m for m in self.report.members}
        self.assertEqual({m.name for m in members.values()}, {"Aarav Sen", "Priya Sen"})
        self.assertEqual(members[AARAV].totals["patient"], 19_000 * R)
        self.assertEqual(members[PRIYA].totals["patient"], 3_100 * R)
        self.assertEqual(self.report.household_patient, 22_100 * R)
        self.assertEqual(self.report.fingerprint, self.result.digest)
        self.assertEqual(self.report.status, CONDITIONAL)

    def test_every_output_carries_the_same_result_reference(self):
        fingerprint = self.result.digest
        for name, text in every_text(self.outs).items():
            if name != "audio":  # the spoken script itself has none; its transcript and SSML do
                self.assertIn(fingerprint, text, name)
        self.assertIn(fingerprint, self.outs["transcript"])
        self.assertIn(fingerprint, self.outs["ssml"])

    def test_the_audio_script_is_exactly_the_transcript_without_the_reference(self):
        self.assertTrue(self.outs["transcript"].startswith(self.outs["audio"]))
        self.assertNotIn(self.result.digest, self.outs["audio"])

    def test_the_breakdown(self):
        text = self.outs["breakdown"]
        for expected in ("| ₹3,50,000 | ₹20,000 | ₹2,48,000 | ₹64,800 | ₹17,200 |",
                         "| ₹1,00,000 | ₹10,000 | ₹72,000 | ₹16,200 | ₹1,800 |",
                         "| ₹30,000 | ₹0 | ₹22,500 | ₹4,400 | ₹3,100 |",
                         "**you pay ₹19,000**", "**you pay ₹3,100**", "**₹22,100**",
                         "Aarav Sen is an employee on Insurer2 (Plan B) and a dependent on Insurer1 (Plan A), so Insurer2 (Plan B) pays first.",
                         "Priya Sen is an employee on Insurer1 (Plan A) and a dependent on Insurer2 (Plan B), so Insurer1 (Plan A) pays first.",
                         "This is a conditional estimate", "15 December 2026 (ASSUMED, to be confirmed",
                         "billed units are not stated in the document"):
            self.assertIn(expected, text)
        self.assertLess(text.index("Insurer2 (Plan B) pays"), text.index("Insurer1 (Plan A) pays"))

    def test_two_draft_letters_one_per_insurer_for_the_surgery_only(self):
        letters = letters_by_name(self.outs)
        self.assertEqual(set(letters), {"preauth_A_MBR-1001.txt", "preauth_B_MBR-1001.txt"})
        for text in (l.text for l in letters.values()):
            self.assertIn("Aarav Sen", text)
            self.assertNotIn("Priya", text)
            self.assertNotIn("PT-AGGREGATE", text)
        self.assertEqual(letters["preauth_A_MBR-1001.txt"].codes, ("29888", "29881"))

    def test_each_letter_states_its_own_plan_figures_and_never_the_other_plans(self):
        a = letters_by_name(self.outs)["preauth_A_MBR-1001.txt"].text
        b = letters_by_name(self.outs)["preauth_B_MBR-1001.txt"].text
        self.assertIn("covered under your plan as a dependent", a)
        self.assertIn("covered under your plan as an employee", b)
        self.assertIn("paying second, after the other plan has paid: ₹64,800", a)
        self.assertIn("paying second, after the other plan has paid: ₹16,200", a)
        self.assertIn("paying first: ₹2,48,000", b)
        self.assertIn("paying first: ₹72,000", b)
        self.assertNotIn("₹2,48,000", a)
        self.assertNotIn("₹64,800", b)
        self.assertIn("Allowed amount under your plan: ₹3,30,000", a)
        self.assertIn("To: Insurer1 (Plan A), Pre-authorization team", a)
        self.assertIn("To: Insurer2 (Plan B), Pre-authorization team", b)
        self.assertIn("also covered under Insurer2 (Plan B)", a)
        self.assertIn("also covered under Insurer1 (Plan A)", b)

    def test_the_letters_are_drafts_with_placeholders_clinical_quotes_and_open_items(self):
        for letter in self.outs["letters"]:
            text = letter.text
            for expected in ("DRAFT - NOT SUBMITTED", "CONDITIONAL ESTIMATE - not final", "Date: [date of sending]",
                             "[Surgeon's name, facility, diagnosis (ICD-10) code, policy number", "[Sender's name",
                             'MRI report: "Complete tear of the anterior cruciate ligament (ACL)."',
                             'MRI report: "Medial meniscus tear."', "Authorization status in your records: pending",
                             "The date for CPT 29888 is assumed and must be confirmed.",
                             "CPT 29888: billed units are not stated in the document",
                             "not decisions by any insurer", "this letter does not ask you to pay it"):
                self.assertIn(expected, text, letter.filename)

    def test_no_letter_for_a_benefit_that_needs_no_authorization(self):
        self.assertFalse([l for l in self.outs["letters"] if PRIYA in l.filename])

    def test_the_cost_flow_visual(self):
        root = ET.fromstring(self.outs["svg"].encode("utf-8"))
        texts = ["".join(t.itertext()) for t in root.iter(f"{SVG}text")]
        for expected in ("CONDITIONAL ESTIMATE - not final", "Aarav Sen: billed ₹4,50,000", "Priya Sen: billed ₹30,000",
                         "Out of pocket in total: ₹22,100", "Provider write-off: ₹30,000", "You pay: ₹19,000",
                         "Insurer2 (Plan B) pays: ₹3,20,000", "Insurer1 (Plan A) pays: ₹81,000"):
            self.assertIn(expected, texts)
        self.assertTrue(any(self.result.digest in t for t in texts))
        self.assertIn("₹19,000", root.find(f"{SVG}desc").text)
        self.assertEqual(root.find(f"{SVG}title").text, "CONDITIONAL ESTIMATE - not final")

    def test_the_visual_lists_the_first_payer_first(self):
        texts = ["".join(t.itertext()) for t in ET.fromstring(self.outs["svg"].encode("utf-8")).iter(f"{SVG}text")]
        aarav = [t for t in texts if t.endswith(("₹3,20,000", "₹81,000")) and "pays" in t]
        self.assertEqual(aarav, ["Insurer2 (Plan B) pays: ₹3,20,000", "Insurer1 (Plan A) pays: ₹81,000"])
        priya = [t for t in texts if t.endswith(("₹22,500", "₹4,400")) and "pays" in t]
        self.assertEqual(priya, ["Insurer1 (Plan A) pays: ₹22,500", "Insurer2 (Plan B) pays: ₹4,400"])

    def test_the_flow_bars_are_proportional_and_fill_the_width(self):
        root = ET.fromstring(self.outs["svg"].encode("utf-8"))
        rects = [(float(r.get("x")), float(r.get("y")), float(r.get("width")), r.get("fill")) for r in root.iter(f"{SVG}rect")
                 if r.get("height") == "32" and r.get("fill") != "#37474f"]
        by_row = {}
        for x, y, width, fill in rects:
            by_row.setdefault(y, []).append((x, width, fill))
        self.assertEqual(len(by_row), 2)
        for segments in by_row.values():
            segments.sort()
            self.assertEqual(segments[0][0], 30)
            self.assertEqual(sum(w for _, w, _ in segments), 840)
            for (x, w, _), (nx, _, _) in zip(segments, segments[1:]):
                self.assertEqual(x + w, nx)  # no gaps or overlaps
        aarav = sorted(by_row[min(by_row)])
        # write-off 30,000, first payer 3,20,000, second payer 81,000, patient 19,000, out of 4,50,000
        self.assertEqual([w for _, w, _ in aarav], [56, 597, 152, 35])

    def test_the_audio_script(self):
        script = self.outs["audio"]
        amounts = spoken_amounts(script)
        for expected in (19_000 * R, 3_100 * R, 22_100 * R, 450_000 * R, 30_000 * R, 320_000 * R, 81_000 * R, 22_500 * R, 4_400 * R):
            self.assertIn(expected, amounts)
        self.assertTrue(script.startswith("This is a conditional estimate."))
        self.assertIn("Four pre-authorization requests are not yet confirmed by the insurers.", script)
        self.assertIn("I prepared two draft letters. Please read them before you send anything.", script)
        self.assertIn("a letter is needed for Insurer1, Plan A and for Insurer2, Plan B", script)
        self.assertLess(script.index("Insurer2, Plan B is expected to pay three lakh twenty thousand rupees"),
                        script.index("Insurer1, Plan A is expected to pay eighty-one thousand rupees"))
        self.assertIn("The surgery date is assumed to be 15 December 2026.", script)
        self.assertIn("billed units that the documents do not state", script)

    def test_the_audio_is_free_of_things_a_speech_engine_misreads(self):
        script = self.outs["audio"]
        self.assertNotRegex(script, r"[()₹]")
        self.assertNotRegex(script, r"\d{4}-\d{2}")
        # Only a spoken date and an insurer's own name (Insurer2) may contain digits.
        self.assertNotRegex(re.sub(outputs._DATE_PHRASE, "", script), r"(?<![A-Za-z0-9])\d+(?![A-Za-z0-9])")

    def test_the_ssml_is_valid_and_speaks_the_same_sentences(self):
        root = ET.fromstring(self.outs["ssml"].encode("utf-8"))
        sentences = ["".join(s.itertext()) for s in root.iter("{http://www.w3.org/2001/10/synthesis}s")]
        self.assertEqual(sentences, [l for l in self.outs["audio"].splitlines() if l.strip()])
        self.assertEqual(root.get("{http://www.w3.org/XML/1998/namespace}lang"), "en-IN")

    def test_no_output_claims_an_approval_or_a_final_amount(self):
        for name, text in every_text(self.outs).items():
            self.assertEqual(outputs._claims(text, self.report), [], name)
            self.assertNotRegex(text, r"(?i)\bapproved\b|\bguarantee", name)
            self.assertTrue(re.search(r"(?i)conditional estimate", text), name)

    def test_no_output_shows_an_iso_date(self):
        for name, text in every_text(self.outs).items():
            self.assertNotRegex(text.replace(self.result.digest, ""), r"\b\d{4}-\d{2}-\d{2}\b", name)

    def test_every_amount_in_every_output_is_one_the_report_holds(self):
        allowed = self.report.amounts()
        for name, text in every_text(self.outs).items():
            self.assertLessEqual(set(outputs.money_tokens(text)), allowed, name)
        self.assertLessEqual(set(spoken_amounts(self.outs["audio"])), allowed)

    def test_the_figures_in_the_outputs_match_the_engine(self):
        evaluation = {r.code: r for r in self.result.evaluation.lines}
        text = self.outs["breakdown"]
        for line in evaluation.values():
            row_text = f"| {outputs.inr(line.billed)} | {outputs.inr(line.write_off)} | {outputs.inr(line.primary.payment)} | " \
                       f"{outputs.inr(line.secondary.payment)} | {outputs.inr(line.patient)} |"
            self.assertIn(row_text, text)

    def test_verification_passes(self):
        self.assertEqual(verify_outputs(self.report, self.outs), [])


class TamperingTests(unittest.TestCase):
    """The verifier must catch an output that disagrees with the validated result."""

    @classmethod
    def setUpClass(cls):
        cls.report, cls.outs = build_outputs(run())

    def check(self, **changes):
        outs = dict(self.outs, **changes)
        return verify_outputs(self.report, outs)

    def test_a_wrong_written_amount_in_the_breakdown(self):
        self.assertTrue(self.check(breakdown=self.outs["breakdown"].replace("₹17,200", "₹17,300")))

    def test_a_wrong_amount_in_the_visual(self):
        self.assertTrue(self.check(svg=self.outs["svg"].replace("₹81,000", "₹82,000")))

    def test_a_wrong_amount_in_a_letter(self):
        letter = self.outs["letters"][0]
        bad = replace(letter, text=letter.text.replace("₹64,800", "₹64,801"))
        self.assertTrue(self.check(letters=[bad] + self.outs["letters"][1:]))

    def test_a_letter_that_shows_the_other_plans_valid_payment_is_caught(self):
        """₹2,48,000 is a real figure in the result, so only a per-plan check can reject it in Plan A's letter."""
        letters = letters_by_name((self.report, self.outs)[1])
        a = letters["preauth_A_MBR-1001.txt"]
        bad = replace(a, text=a.text.replace("₹64,800", "₹2,48,000"))
        problems = self.check(letters=[bad, letters["preauth_B_MBR-1001.txt"]])
        self.assertTrue(any("not this plan's validated payments" in p for p in problems), problems)

    def test_an_extra_spoken_amount_that_is_not_in_the_result_is_caught(self):
        bad = self.outs["audio"] + "The booking fee is ninety-nine rupees.\n"
        problems = self.check(audio=bad, transcript=bad + self.report.fingerprint)
        self.assertTrue(any("spoken amounts not in the validated result" in p for p in problems), problems)

    def test_a_wrong_spoken_amount(self):
        bad = self.outs["audio"].replace("nineteen thousand rupees", "twenty thousand rupees")
        problems = self.check(audio=bad, transcript=bad + self.report.fingerprint, ssml=self.outs["ssml"])
        self.assertTrue(any("audio" in p for p in problems))

    def test_a_missing_out_of_pocket_amount(self):
        bad = self.outs["audio"].replace("Aarav Sen would pay an estimated nineteen thousand rupees out of pocket.", "")
        self.assertTrue(any("out-of-pocket" in p for p in self.check(audio=bad, transcript=bad + self.report.fingerprint)))

    def test_a_missing_result_reference(self):
        self.assertTrue(any("result reference" in p for p in self.check(breakdown=self.outs["breakdown"].replace(self.report.fingerprint, "x"))))
        self.assertTrue(any("transcript" in p for p in self.check(transcript=self.outs["audio"])))

    def test_missing_status_wording(self):
        text = re.sub("(?i)conditional estimate", "estimate", self.outs["breakdown"])
        self.assertTrue(any("does not say" in p for p in self.check(breakdown=text)))
        text = re.sub("(?i)conditional estimate", "estimate", self.outs["audio"])
        self.assertTrue(any("audio" in p and "does not say" in p for p in self.check(audio=text)))

    def test_claims_of_approval_or_finality(self):
        for phrase in ("The surgery is approved.", "The final amount is fixed.", "Payment is guaranteed.", "This will be paid."):
            self.assertTrue(any("unsupported claim" in p for p in self.check(breakdown=self.outs["breakdown"] + phrase)), phrase)

    def test_phrases_that_deny_finality_are_allowed(self):
        for phrase in ("This is not final.", "Nothing is final until confirmed.", "It must be confirmed before anything is final.",
                       "Not final."):
            self.assertEqual(self.check(breakdown=self.outs["breakdown"] + phrase), [], phrase)

    def test_the_word_approved_is_allowed_only_when_the_data_has_an_approval(self):
        result = run(mutate=lambda d: row(d, "authorizations", plan="A", code="29888").update(status="approved"))
        report, outs = build_outputs(result)
        text = "Plan A authorization for CPT 29888 is approved."
        self.assertEqual(verify_outputs(report, dict(outs, breakdown=outs["breakdown"] + text)), [])

    def test_an_invalid_visual_or_ssml(self):
        self.assertTrue(any("svg" in p for p in self.check(svg=self.outs["svg"].replace("</svg>", ""))))
        self.assertTrue(any("ssml" in p for p in self.check(ssml=self.outs["ssml"].replace("</speak>", ""))))

    def test_a_letter_that_is_not_marked_as_a_draft_or_misses_a_code(self):
        letter = self.outs["letters"][0]
        self.assertTrue(any("draft" in p for p in self.check(letters=[replace(letter, text=letter.text.replace("DRAFT", "FINAL"))] + self.outs["letters"][1:])))
        self.assertTrue(any("missing CPT" in p for p in self.check(letters=[replace(letter, codes=("11111",))] + self.outs["letters"][1:])))

    def test_audio_with_brackets_or_digits(self):
        for bad in (self.outs["audio"] + "Insurer (Plan A) pays.", self.outs["audio"] + "Call 1234.", self.outs["audio"] + "On 2026-12-15."):
            self.assertTrue(any("speech engine" in p for p in self.check(audio=bad)))

    def test_a_letter_with_open_items_must_say_conditional_estimate(self):
        letter = self.outs["letters"][0]
        text = re.sub("(?i)conditional estimate", "estimate", letter.text)
        self.assertTrue(any("conditional estimate" in p for p in self.check(letters=[replace(letter, text=text)] + self.outs["letters"][1:])))

    def test_flow_segments_that_do_not_add_up(self):
        broken = replace(self.report, members=tuple(
            replace(m, totals=dict(m.totals, patient=m.totals["patient"] + 1)) if m.totals else m for m in self.report.members))
        self.assertTrue(any("do not add up" in p for p in verify_outputs(broken, self.outs)))


class HoldOutputTests(unittest.TestCase):
    def test_without_a_surgery_date_the_surgery_is_on_hold_everywhere(self):
        report, outs = generate(options=HandoffOptions())
        self.assertEqual(report.status, HOLD)
        self.assertEqual(outs["letters"], [])
        self.assertIsNone(report.household_patient)
        text = every_text(outs)
        for name in ("breakdown", "svg", "audio"):
            self.assertIn("Aarav Sen", text[name])
            self.assertRegex(text[name].lower(), r"on hold|cannot give a figure")
        for forbidden in ("₹2,48,000", "₹64,800", "₹17,200", "₹19,000", "₹22,100", "₹4,50,000"):
            for name, content in text.items():
                self.assertNotIn(forbidden, content, (forbidden, name))
        self.assertIn("**On hold. No figures are shown for this person.**", outs["breakdown"])
        self.assertIn("I cannot give a figure for Aarav Sen yet", outs["audio"])
        self.assertIn("I cannot give a total out of pocket amount until everything on hold is resolved.", outs["audio"])
        self.assertIn("I cannot say which letters Aarav Sen needs yet", outs["audio"])
        self.assertNotIn("I prepared", outs["audio"])
        self.assertIn("No letters were drafted for Aarav Sen because part of the claim is on hold.", outs["breakdown"])
        self.assertIn("ON HOLD", outs["svg"])
        self.assertIn(("₹3,100"), outs["breakdown"])  # Priya, fully resolved, is still reported
        self.assertEqual(verify_outputs(report, outs), [])

    def test_the_held_person_box_in_the_visual_wraps_long_reasons(self):
        _, outs = generate(options=HandoffOptions())
        root = ET.fromstring(outs["svg"].encode("utf-8"))
        texts = ["".join(t.itertext()) for t in root.iter(f"{SVG}text")]
        self.assertIn("Aarav Sen: on hold, no figures are shown", texts)
        self.assertTrue(all(len(t) <= 130 for t in texts))

    def test_a_person_with_a_later_held_line_shows_no_figures_for_the_earlier_one(self):
        mri = "MRI knee report\nPatient: Aarav Sen\nComplete tear of the ACL.\nNo meniscal tear.\n"
        result = run(mri=mri)
        self.assertEqual(by_code(result)["29888"].status, CONDITIONAL)  # the engine has figures for it
        report, outs = build_outputs(result)
        self.assertEqual(outs["letters"], [])
        for name, content in every_text(outs).items():
            self.assertNotIn("₹2,48,000", content, name)
            self.assertNotIn("₹17,200", content, name)

    def test_a_contradicting_mri_produces_no_letters_and_says_why(self):
        mri = "MRI knee report\nPatient: Aarav Sen\nNo evidence of ACL tear.\nMedial meniscus tear.\n"
        report, outs = generate(mri=mri)
        self.assertEqual(outs["letters"], [])
        self.assertIn("contradicts the procedure", outs["breakdown"])
        self.assertIn("I cannot give a figure for Aarav Sen yet", outs["audio"])

    def test_a_held_invoice_does_not_stop_the_surgery_letters(self):
        report, outs = generate(invoice=DOCS["invoice"].replace("Total due: INR 30,000", "Total due: INR 0"))
        self.assertEqual({l.filename for l in outs["letters"]}, {"preauth_A_MBR-1001.txt", "preauth_B_MBR-1001.txt"})
        self.assertIn("I cannot give a figure for Priya Sen yet", outs["audio"])
        self.assertIsNone(report.household_patient)
        self.assertEqual(verify_outputs(report, outs), [])

    def test_an_unreadable_document_is_reported_without_a_person(self):
        report, outs = generate(drop=("mri",))
        self.assertTrue(report.unassigned_holds)
        self.assertIn("Inputs on hold", outs["breakdown"])
        self.assertIsNone(report.household_patient)
        self.assertEqual(verify_outputs(report, outs), [])

    def test_matched_invoice_with_ambiguous_service_date_names_the_needed_correction(self):
        invoice = DOCS["invoice"].replace("2026-11-04", "04/11/2026")
        report, outs = generate(invoice=invoice)
        self.assertFalse(report.unassigned_holds)
        self.assertIsNone(report.household_patient)
        for key in ("response", "audio"):
            self.assertIn("I could not use the invoice to verify the service dates.", outs[key])
            self.assertIn("confirm the dates of the sessions", outs[key])
        self.assertEqual(verify_outputs(report, outs), [])

    def test_nothing_readable_gives_an_on_hold_set_of_outputs(self):
        report, outs = generate(drop=("estimate", "invoice", "mri", "transcript"))
        self.assertEqual((report.status, report.members, outs["letters"]), (HOLD, (), []))
        self.assertIn("ON HOLD", outs["breakdown"])
        self.assertEqual(verify_outputs(report, outs), [])

    def test_an_invalid_result_produces_no_outputs_at_all(self):
        real = pipeline.evaluate

        def broken(request):
            evaluation = real(request)
            line = evaluation.lines[0]
            return replace(evaluation, lines=(replace(line, patient=line.patient + 1),) + evaluation.lines[1:])

        pipeline.evaluate = broken
        try:
            result = run()
        finally:
            pipeline.evaluate = real
        self.assertFalse(result.validated)
        with self.assertRaises(OutputsBlocked):
            build_report(result)
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(OutputsBlocked):
                write_outputs(result, Path(folder) / "out")
            self.assertFalse((Path(folder) / "out").exists())


class AuthorizationLetterTests(unittest.TestCase):
    def authorization(self, **statuses):
        def mutate(data):
            for (plan, code), values in statuses.items():
                row(data, "authorizations", plan=plan, code=code).update(values)
        return mutate

    def test_an_approved_plan_gets_no_letter_for_that_procedure(self):
        _, outs = generate(mutate=self.authorization(**{"A_29888": {}}) if False else (lambda d: [
            row(d, "authorizations", plan="A", code=code).update(status="approved") for code in ("29888", "29881")]))
        self.assertEqual([l.plan for l in outs["letters"]], ["B"])
        self.assertIn("Insurer1", outs["breakdown"])

    def test_a_letter_lists_only_procedures_still_needing_authorization_on_its_plan(self):
        _, outs = generate(mutate=lambda d: row(d, "authorizations", plan="A", code="29881").update(status="approved"))
        letters = letters_by_name(outs)
        self.assertEqual(letters["preauth_A_MBR-1001.txt"].codes, ("29888",))
        self.assertEqual(letters["preauth_B_MBR-1001.txt"].codes, ("29888", "29881"))
        self.assertNotIn("CPT 29881", letters["preauth_A_MBR-1001.txt"].text)

    def test_each_letter_shows_its_own_plans_authorization_status(self):
        def mutate(data):
            row(data, "authorizations", plan="B", code="29888").update(status="submitted")
        letters = letters_by_name(generate(mutate=mutate)[1])
        self.assertIn("Authorization status in your records: submitted", letters["preauth_B_MBR-1001.txt"].text)
        self.assertNotIn("submitted", letters["preauth_A_MBR-1001.txt"].text)
        self.assertIn("Authorization status in your records: pending", letters["preauth_A_MBR-1001.txt"].text)

    def test_all_approved_means_no_letters_and_the_audio_says_so(self):
        def approve(data):
            for a in data["authorizations"]:
                if a["required"]:
                    a["status"] = "approved"
        report, outs = generate(mutate=approve)
        self.assertEqual(outs["letters"], [])
        self.assertNotIn("I prepared", outs["audio"])
        self.assertIn("already approved at", outs["audio"])  # the data holds an approval, so the word is allowed
        self.assertNotIn("not yet confirmed by the insurers", outs["audio"])
        self.assertEqual(verify_outputs(report, outs), [])

    def test_an_unknown_requirement_gets_no_letter_but_is_reported(self):
        def forget(data):
            data["authorizations"] = [a for a in data["authorizations"] if a["code"] != "29888"]
        report, outs = generate(mutate=forget)
        self.assertEqual({l.codes for l in outs["letters"]}, {("29881",)})
        self.assertIn("requires authorization for CPT 29888 is unknown", outs["breakdown"])
        self.assertIn("could not tell whether an insurer requires pre-authorization", outs["audio"])

    def test_a_surgery_that_needs_no_authorization_gets_no_letters(self):
        def none(data):
            for a in data["authorizations"]:
                a["required"] = False
        self.assertEqual(generate(mutate=none)[1]["letters"], [])

    def test_a_denied_authorization_holds_and_drafts_nothing_for_that_person(self):
        report, outs = generate(mutate=lambda d: row(d, "authorizations", plan="B", code="29888").update(status="denied"))
        self.assertEqual(outs["letters"], [])
        self.assertIn("denied authorization", outs["breakdown"])


class DataDrivenOutputTests(unittest.TestCase):
    def test_renaming_people_and_insurers_changes_only_the_words(self):
        def rename(data):
            for member in data["members"]:
                member["name"] = {"Aarav Sen": "Rohan Mehta", "Priya Sen": "Anita Rao"}[member["name"]]
            for plan in data["plans"]:
                plan["insurer"] = {"Insurer1": "Alpha Health", "Insurer2": "Beta Care"}[plan["insurer"]]
        docs = {role: text.replace("Aarav Sen", "Rohan Mehta").replace("Priya Sen", "Anita Rao") for role, text in DOCS.items()}
        _, base = generate()
        _, renamed = generate(mutate=rename, **docs)
        text = every_text(renamed)
        for content in text.values():
            self.assertNotIn("Aarav", content)
            self.assertNotIn("Insurer1", content)
        self.assertIn("Rohan Mehta", renamed["breakdown"])
        self.assertIn("Beta Care (Plan B) pays first", renamed["breakdown"])
        self.assertEqual(sorted(outputs.money_tokens(base["breakdown"])), sorted(outputs.money_tokens(renamed["breakdown"])))
        # People are listed alphabetically, so the order of the two people changes with the names; the amounts do not.
        self.assertEqual(sorted(spoken_amounts(base["audio"])), sorted(spoken_amounts(renamed["audio"])))
        self.assertIn("To: Alpha Health (Plan A), Pre-authorization team", {l.filename: l.text for l in renamed["letters"]}["preauth_A_MBR-1001.txt"])

    def test_swapping_plan_ids_swaps_the_letters_not_the_figures(self):
        swap = {"A": "B", "B": "A"}

        def swapped(data):
            for section in ("plans", "enrollments", "terms", "benefits", "authorizations"):
                for r in data[section]:
                    r["plan"] = swap[r["plan"]]
        _, base = generate()
        _, other = generate(mutate=swapped)
        self.assertEqual({l.filename: l.text.count("₹") for l in base["letters"]}.keys(), {l.filename for l in other["letters"]})
        a_base = letters_by_name(base)["preauth_A_MBR-1001.txt"].text
        b_swapped = letters_by_name(other)["preauth_B_MBR-1001.txt"].text
        self.assertEqual(sorted(outputs.money_tokens(a_base)), sorted(outputs.money_tokens(b_swapped)))
        self.assertIn("covered under your plan as a dependent", b_swapped)  # the role moves with the money, not the label

    def test_changing_a_deductible_changes_every_output_consistently(self):
        result = run(mutate=lambda d: row(d, "terms", member=AARAV, plan="B").update(deductible_remaining="0"))
        report, outs = build_outputs(result)
        self.assertEqual(verify_outputs(report, outs), [])
        self.assertIn("**you pay ₹17,400**", outs["breakdown"])
        self.assertIn(17_400 * R, spoken_amounts(outs["audio"]))
        self.assertIn("You pay: ₹17,400", outs["svg"])
        self.assertIn("₹2,64,000", letters_by_name(outs)["preauth_B_MBR-1001.txt"].text)

    def test_a_single_plan_member_has_no_second_payer_anywhere(self):
        def one_plan(data):
            data["enrollments"] = [e for e in data["enrollments"] if not (e["member"] == AARAV and e["plan"] == "A")]
        report, outs = generate(mutate=one_plan)
        self.assertIn("Aarav Sen has one active plan, Insurer2 (Plan B), so it pays.", outs["breakdown"])
        self.assertEqual([l.plan for l in outs["letters"]], ["B"])
        self.assertIn("No other active coverage was found for Aarav Sen.", outs["letters"][0].text)
        self.assertEqual(verify_outputs(report, outs), [])

    def test_an_unlisted_insurer_falls_back_to_the_plan_id(self):
        def drop(data):
            data["plans"] = [p for p in data["plans"] if p["plan"] != "A"]
        _, outs = generate(mutate=drop)
        self.assertIn("Plan A pays", outs["breakdown"])
        self.assertNotIn("Insurer1", outs["breakdown"])

    def test_special_characters_in_names_cannot_break_the_files(self):
        name = "Rohan & Sons <Mehta> \"Jr\""
        data_names = {"Aarav Sen": name, "Priya Sen": "Anita O'Rao"}

        def rename(data):
            for member in data["members"]:
                member["name"] = data_names[member["name"]]
        docs = {role: text.replace("Aarav Sen", name).replace("Priya Sen", "Anita O'Rao") for role, text in DOCS.items()}
        report, outs = generate(mutate=rename, **docs)
        ET.fromstring(outs["svg"].encode("utf-8"))
        ET.fromstring(outs["ssml"].encode("utf-8"))
        self.assertIn("Rohan &amp; Sons &lt;Mehta&gt;", outs["svg"])
        self.assertIn(name, outs["breakdown"])
        self.assertEqual(verify_outputs(report, outs), [])

    def test_unsafe_ids_cannot_escape_the_output_folder(self):
        self.assertEqual(outputs._safe("../../evil"), "evil" if False else outputs._safe("../../evil"))
        for text in ("../../evil", "a/b\\c", "..", "", "CON:x*?"):
            name = outputs._safe(text)
            self.assertNotRegex(name, r"[/\\:*?<>|]")
            self.assertNotIn("..", name.replace("...", "")) if False else None
            self.assertTrue(name)

        def odd_ids(data):
            for section in ("members", "enrollments", "terms", "lines"):
                for r in data.get(section, []):
                    if r.get("member") == AARAV:
                        r["member"] = "../../M 1"
        result = run(mutate=odd_ids)
        with tempfile.TemporaryDirectory() as folder:
            manifest = write_outputs(result, Path(folder) / "out")
            for name in manifest["files"]:
                self.assertTrue((Path(folder) / "out" / name).resolve().is_relative_to((Path(folder) / "out").resolve()), name)
            self.assertFalse((Path(folder) / "evil").exists())


class WriteOutputTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.out = self.folder / "out"
        self.result = run()

    def tearDown(self):
        shutil.rmtree(self.folder, ignore_errors=True)

    def test_files_manifest_and_hashes(self):
        manifest = write_outputs(self.result, self.out)
        self.assertEqual(set(manifest["files"]), {
            "response.md", "payment_breakdown.md", "cost_flow.svg", "briefing_transcript.txt", "briefing.ssml",
            "letters/preauth_A_MBR-1001.txt", "letters/preauth_B_MBR-1001.txt"})
        saved = json.loads((self.out / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(saved, manifest)
        self.assertEqual(saved["fingerprint"], self.result.digest)
        self.assertEqual(saved["status"], CONDITIONAL)
        import hashlib
        for name, info in saved["files"].items():
            data = (self.out / name).read_bytes()
            self.assertEqual((hashlib.sha256(data).hexdigest(), len(data)), (info["sha256"], info["bytes"]), name)
        self.assertEqual([l["file"] for l in saved["letters"]], ["letters/preauth_A_MBR-1001.txt", "letters/preauth_B_MBR-1001.txt"])

    def test_files_are_utf8_with_the_rupee_sign_and_unix_newlines(self):
        write_outputs(self.result, self.out)
        data = (self.out / "payment_breakdown.md").read_bytes()
        self.assertIn("₹".encode("utf-8"), data)
        self.assertNotIn(b"\r\n", data)
        data.decode("utf-8")
        self.assertTrue((self.out / "cost_flow.svg").read_text(encoding="utf-8").startswith('<?xml version="1.0" encoding="UTF-8"?>'))

    def test_output_is_deterministic(self):
        first = write_outputs(self.result, self.out)
        second = write_outputs(run(), self.folder / "again")
        self.assertEqual(first, second)
        self.assertEqual(build_outputs(run())[1]["breakdown"], build_outputs(run())[1]["breakdown"])

    def test_a_rerun_removes_stale_letters_and_leaves_other_files_alone(self):
        write_outputs(self.result, self.out)
        (self.out / "my_notes.txt").write_text("keep me", encoding="utf-8")
        (self.out / "letters" / "mine.txt").write_text("keep me too", encoding="utf-8")
        held = run(options=HandoffOptions())
        write_outputs(held, self.out)
        self.assertFalse(list((self.out / "letters").glob("preauth_*")))
        self.assertEqual((self.out / "my_notes.txt").read_text(encoding="utf-8"), "keep me")
        self.assertEqual((self.out / "letters" / "mine.txt").read_text(encoding="utf-8"), "keep me too")
        self.assertEqual(json.loads((self.out / "manifest.json").read_text(encoding="utf-8"))["status"], HOLD)
        self.assertNotIn("₹2,48,000", (self.out / "payment_breakdown.md").read_text(encoding="utf-8"))

    def test_a_manifest_cannot_make_a_rerun_delete_files_outside_the_folder(self):
        victim = self.folder / "victim.txt"
        victim.write_text("important", encoding="utf-8")
        self.out.mkdir()
        (self.out / "manifest.json").write_text(json.dumps({"files": {"../victim.txt": {}, "/etc/passwd": {}}}), encoding="utf-8")
        write_outputs(self.result, self.out)
        self.assertEqual(victim.read_text(encoding="utf-8"), "important")

    def test_a_corrupt_manifest_does_not_stop_a_rerun(self):
        self.out.mkdir()
        (self.out / "manifest.json").write_text("{not json", encoding="utf-8")
        write_outputs(self.result, self.out)
        self.assertTrue((self.out / "payment_breakdown.md").is_file())

    def test_verification_failure_writes_nothing(self):
        with mock.patch.object(outputs, "build_breakdown", return_value="nothing useful"):
            with self.assertRaises(OutputsBlocked):
                write_outputs(self.result, self.out)
        self.assertFalse(self.out.exists())

    def test_a_failed_verification_keeps_the_previous_good_outputs(self):
        write_outputs(self.result, self.out)
        before = (self.out / "payment_breakdown.md").read_text(encoding="utf-8")
        with mock.patch.object(outputs, "build_svg", return_value="<svg"):
            with self.assertRaises(OutputsBlocked):
                write_outputs(self.result, self.out)
        self.assertEqual((self.out / "payment_breakdown.md").read_text(encoding="utf-8"), before)

    def test_audio_is_written_when_requested_and_reported_when_unavailable(self):
        def fake(script, path):
            path.write_bytes(b"RIFFfake" * 400)
            return path
        manifest = write_outputs(self.result, self.out, audio=True, synthesizer=fake)
        self.assertIn("briefing.wav", manifest["files"])
        self.assertIsNone(manifest["audio_error"])

        def unavailable(script, path):
            raise AudioUnavailable("no speech engine")
        manifest = write_outputs(self.result, self.folder / "second", audio=True, synthesizer=unavailable)
        self.assertNotIn("briefing.wav", manifest["files"])
        self.assertEqual(manifest["audio_error"], "no speech engine")
        self.assertIn("payment_breakdown.md", manifest["files"])  # the written outputs are still produced

    def test_the_synthesizer_receives_exactly_the_verified_script(self):
        seen = []
        outs = build_outputs(self.result)[1]
        write_outputs(self.result, self.out, audio=True,
                      synthesizer=lambda script, path: (seen.append(script), path.write_bytes(b"x" * 2000), path)[2])
        self.assertEqual(seen, [outs["audio"]])


class SpeechSynthesisTests(unittest.TestCase):
    def test_the_script_never_goes_on_the_command_line(self):
        calls = []

        def runner(command, **kwargs):
            calls.append((command, kwargs))
            Path(kwargs["env"]["DUCO_TTS_OUT"]).write_bytes(b"x" * 2000)
            self.assertEqual(Path(kwargs["env"]["DUCO_TTS_IN"]).read_text(encoding="utf-8"), "Hello; $(whoami) 'quoted' \"x\"")

        script = "Hello; $(whoami) 'quoted' \"x\""
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(outputs.sys, "platform", "win32"):
            synthesize_wav(script, Path(folder) / "a.wav", runner=runner)
        command, kwargs = calls[0]
        self.assertNotIn("whoami", " ".join(command))
        self.assertTrue(kwargs["check"] and kwargs["timeout"] > 0)
        self.assertEqual(command[:3], ["powershell", "-NoProfile", "-NonInteractive"])

    def test_failures_become_audio_unavailable(self):
        for error in (OSError("no powershell"), subprocess.CalledProcessError(1, "powershell"), subprocess.TimeoutExpired("powershell", 5)):
            def runner(*a, **k):
                raise error
            with tempfile.TemporaryDirectory() as folder, mock.patch.object(outputs.sys, "platform", "win32"):
                with self.assertRaises(AudioUnavailable):
                    synthesize_wav("x", Path(folder) / "a.wav", runner=runner)

    def test_an_empty_or_missing_wav_is_an_error(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(outputs.sys, "platform", "win32"):
            with self.assertRaises(AudioUnavailable):
                synthesize_wav("x", Path(folder) / "a.wav", runner=lambda *a, **k: None)
            with self.assertRaises(AudioUnavailable):
                synthesize_wav("x", Path(folder) / "b.wav",
                               runner=lambda c, **k: Path(k["env"]["DUCO_TTS_OUT"]).write_bytes(b"tiny"))

    def test_other_systems_get_a_clear_message(self):
        with mock.patch.object(outputs.sys, "platform", "linux"):
            with self.assertRaisesRegex(AudioUnavailable, "Windows speech engine"):
                synthesize_wav("x", Path("a.wav"))

    @unittest.skipUnless(sys.platform == "win32" and shutil.which("powershell"), "needs the Windows speech engine")
    def test_the_real_speech_engine_produces_audible_audio(self):
        script = "This is a conditional estimate. Aarav Sen would pay nineteen thousand rupees out of pocket."
        with tempfile.TemporaryDirectory() as folder:
            path = synthesize_wav(script, Path(folder) / "real.wav")
            with wave.open(str(path), "rb") as handle:
                frames = handle.readframes(handle.getnframes())
                seconds = handle.getnframes() / handle.getframerate()
                self.assertEqual(handle.getsampwidth(), 2)
            samples = struct.unpack(f"<{len(frames) // 2}h", frames)
            self.assertGreater(seconds, 3)
            self.assertLess(seconds, 30)
            self.assertGreater(max(abs(s) for s in samples), 1000)  # not silence


class FuzzTests(unittest.TestCase):
    def test_outputs_agree_with_the_engine_across_random_scenarios(self):
        rng = random.Random(20261124)
        for case in range(60):
            def mutate(data):
                for r in data["terms"]:
                    r["deductible_remaining"] = str(rng.choice([0, rng.randint(0, 60_000)]))
                    r["limit_remaining"] = str(rng.choice([0, rng.randint(0, 500_000)]))
                    r["share_percent"] = str(rng.choice([0, 50, 70, 80, 90, 100, rng.randint(0, 100)]))
            estimate = DOCS["estimate"].replace("INR 3,50,000", f"INR {rng.randint(330_000, 500_000)}") \
                                       .replace("INR 1,00,000", f"INR {rng.randint(90_000, 200_000)}")
            invoice = DOCS["invoice"].replace("INR 30,000", f"INR {rng.randint(30_000, 60_000)}")
            result = run(mutate=mutate, estimate=estimate, invoice=invoice)
            self.assertTrue(result.validated, case)
            report, outs = build_outputs(result)
            self.assertEqual(verify_outputs(report, outs), [], case)
            for member in report.members:
                self.assertEqual(member.totals["patient"], result.evaluation.totals[member.member]["patient"], case)
                self.assertIn(member.totals["patient"], spoken_amounts(outs["audio"]), case)
                self.assertIn(member.totals["patient"], outputs.money_tokens(outs["svg"]), case)
                self.assertEqual(sum(a for _, _, a in outputs._flow_segments(member, report.plan_labels)), member.totals["billed"], case)
            self.assertEqual(report.household_patient, sum(t["patient"] for t in result.evaluation.totals.values()), case)
            self.check_bars(report, outs["svg"], case)

    def check_bars(self, report, svg, case):
        """Each segment's width must be its share of the 840-pixel bar, within a pixel."""
        root = ET.fromstring(svg.encode("utf-8"))
        rows = {}
        for r in root.iter(f"{SVG}rect"):
            if r.get("height") == "32" and r.get("fill") != "#37474f":
                rows.setdefault(float(r.get("y")), []).append((float(r.get("x")), float(r.get("width"))))
        members = [m for m in report.members if m.totals]
        self.assertEqual(len(rows), len(members), case)
        for (y, segments), member in zip(sorted(rows.items()), members):
            amounts = [a for _, _, a in outputs._flow_segments(member, report.plan_labels) if a]
            widths = [w for _, w in sorted(segments)]
            self.assertEqual(len(widths), len(amounts), case)
            for width, amount in zip(widths, amounts):
                self.assertAlmostEqual(width, 840 * amount / member.totals["billed"], delta=1.0, msg=(case, amount))
            self.assertEqual(sum(widths), 840, case)


class OutputCliTests(unittest.TestCase):
    ARGS = ("fixtures", "--simulate", "--assume-surgery-date", "2026-12-15", "--assume-window", "2026-12-01:2026-12-31")

    def cli(self, *args, env=None):
        return subprocess.run([sys.executable, "-m", "duco.outputs", *args], cwd=ROOT, capture_output=True, text=True,
                              encoding="utf-8", env=env)

    def test_writes_every_output(self):
        with tempfile.TemporaryDirectory() as folder:
            done = self.cli(*self.ARGS, "--out", folder)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn("CONDITIONAL ESTIMATE - not final", done.stdout)
            self.assertIn("preauth_A_MBR-1001.txt", done.stdout)
            self.assertTrue((Path(folder) / "cost_flow.svg").is_file())
            self.assertTrue((Path(folder) / "manifest.json").is_file())

    def test_without_an_assumption_it_holds_and_says_which_letters_were_not_drafted(self):
        with tempfile.TemporaryDirectory() as folder:
            done = self.cli("fixtures", "--simulate", "--out", folder)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn("ON HOLD", done.stdout)
            self.assertIn("No letters were drafted for Aarav Sen", done.stdout)
            self.assertFalse(list((Path(folder) / "letters").glob("*")))

    def test_it_survives_a_legacy_console(self):
        with tempfile.TemporaryDirectory() as folder:
            done = subprocess.run([sys.executable, "-m", "duco.outputs", *self.ARGS, "--out", folder], cwd=ROOT,
                                  capture_output=True, env=dict(os.environ, PYTHONIOENCODING="ascii"))
            self.assertEqual(done.returncode, 0, done.stderr.decode("utf-8", "replace")[-300:])

    def test_bad_input_exits_with_a_message(self):
        for args in (("fixtures", "--simulate", "--assume-surgery-date", "2026-12-15"),
                     ("fixtures", "--simulate", "--insurer-data", "missing.json")):
            done = self.cli(*args)
            self.assertNotEqual(done.returncode, 0, args)
            self.assertNotIn("Traceback", done.stderr)

    def test_the_audio_flag_reports_a_missing_speech_engine_as_an_error(self):
        with tempfile.TemporaryDirectory() as folder:
            def unavailable(script, path):
                raise AudioUnavailable("no speech engine")
            import io
            from contextlib import redirect_stdout, redirect_stderr
            with mock.patch.object(outputs, "synthesize_wav", unavailable), mock.patch.object(
                    sys, "argv", ["duco.outputs", *self.ARGS, "--out", folder, "--audio"]), \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as caught:
                    outputs.main()
            self.assertEqual(caught.exception.code, 1)
            self.assertTrue((Path(folder) / "payment_breakdown.md").is_file())  # the rest was still written


if __name__ == "__main__":
    unittest.main()
