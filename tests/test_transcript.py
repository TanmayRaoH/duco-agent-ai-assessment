"""Tests that the agent understands the user's message and answers what was asked."""

import re
import sys
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from support import R  # noqa: E402
from test_pipeline import AARAV, DOCS, PRIYA, by_code, run, row  # noqa: E402
from duco import outputs  # noqa: E402
from duco.cob import HOLD  # noqa: E402
from duco.handoff import HandoffOptions  # noqa: E402
from duco.outputs import build_outputs, spoken_amounts, verify_outputs  # noqa: E402
from duco.transcript import ASKS, TranscriptRequest, parse_transcript  # noqa: E402

SAMPLE = DOCS["transcript"]
PARAPHRASES = {
    "primary payer": ("Could you tell me which insurer is the primary payer for my knee operation and Priya's therapy "
                      "invoices? I'd also like to know our total out-of-pocket cost, and please draft the prior "
                      "authorisation requests for each insurer."),
    "plain words": ("Who covers the bills first? What's left for us to pay ourselves? We need the authorization "
                    "paperwork for the insurance companies."),
    "order and own pocket": ("Hello, we have two policies. Can you work out whose insurance goes first, how much we'd "
                             "have to pay from our own pocket, and write the pre-auth forms?"),
    "order of coverage": ("Please explain the order of coverage between our plans, tell me what our share of the cost "
                          "will be, and prepare pre-authorization requests."),
    "shouting": "WHICH PLAN PAYS FIRST?? HOW MUCH WILL WE OWE?? NEED THE PRE-AUTH LETTERS!!",
    "one line": "which insurer pays first, what do we owe, and which pre authorization letters do we need",
}
ALL = ("payment_order", "out_of_pocket", "preauth_letters")


def outs(**docs):
    result = run(**docs)
    report, outputs_ = build_outputs(result)
    return result, report, outputs_


def answer(outputs_, ask):
    return next(a for a in outputs_["answers"] if a.ask == ask)


class ParsingTests(unittest.TestCase):
    def test_the_sample_asks_all_three_questions_in_order(self):
        request = parse_transcript(SAMPLE)
        self.assertEqual(request.asks, ALL)
        self.assertEqual((request.declined, request.defaulted, request.issues), ((), False, ()))
        self.assertTrue(request.all_insurers)
        self.assertEqual(request.insurers_named, ("Insurer1", "Plan A", "Insurer2", "Plan B"))

    def test_each_question_keeps_the_sentence_it_came_from(self):
        request = parse_transcript(SAMPLE)
        self.assertIn("which plan pays first", request.evidence["payment_order"])
        self.assertIn("out of our own pocket", request.evidence["out_of_pocket"])
        self.assertIn("pre-auth letters", request.evidence["preauth_letters"])

    def test_paraphrases_ask_the_same_three_questions(self):
        for name, text in PARAPHRASES.items():
            request = parse_transcript(text)
            self.assertEqual(set(request.asks), set(ALL), name)
            self.assertFalse(request.defaulted, name)
            self.assertEqual(request.declined, (), name)

    def test_the_order_of_the_questions_follows_the_message(self):
        self.assertEqual(parse_transcript("How much will we owe? And who pays first?").asks, ("out_of_pocket", "payment_order"))
        self.assertEqual(parse_transcript("Draft the pre-authorization letters. Which plan pays first?").asks,
                         ("preauth_letters", "payment_order"))

    def test_pays_first_is_recognised_without_a_question_word(self):
        for text in ("I want to know the plan that pays first.", "Tell us which of the two covers us first.",
                     "We need the insurer that pays first for each bill.", "Please say who is paying first."):
            self.assertEqual(parse_transcript(text).asks, ("payment_order",), text)

    def test_a_single_question(self):
        self.assertEqual(parse_transcript("Just tell me how much we will owe.").asks, ("out_of_pocket",))
        self.assertEqual(parse_transcript("Which insurer pays first?").asks, ("payment_order",))
        self.assertEqual(parse_transcript("Please prepare the prior authorisation letters.").asks, ("preauth_letters",))

    def test_a_declined_request_is_never_acted_on(self):
        cases = {
            "Which plan goes first? How much will we owe? No need for any pre-authorization letters right now.": ("preauth_letters",),
            "Tell me who pays first. We don't need the pre-auth letters yet. How much will it cost us?": ("preauth_letters",),
            "I don't care who pays first. How much do we pay?": ("payment_order",),
            "Skip the pre-authorization letters, but tell me what we owe.": ("preauth_letters",),
            "We do not need pre-auth letters. Which plan pays first?": ("preauth_letters",),
        }
        for text, declined in cases.items():
            request = parse_transcript(text)
            self.assertEqual(request.declined, declined, text)
            for ask in declined:
                self.assertNotIn(ask, request.asks, text)
            self.assertTrue(request.asks, text)

    def test_a_negator_in_another_sentence_does_not_decline_a_request(self):
        request = parse_transcript("I don't know the rules. Please prepare the pre-authorization letters.")
        self.assertEqual((request.asks, request.declined), (("preauth_letters",), ()))

    def test_nothing_recognised_answers_everything_and_says_so(self):
        for text in ("Hello, can you help?", "", "   ", "My knee hurts and Priya has bills lying around."):
            request = parse_transcript(text)
            self.assertEqual(request.asks, ALL, text)
            self.assertTrue(request.defaulted, text)
            self.assertEqual(request.declined, (), text)
            self.assertIn("could not tell which question was asked", request.issues[0], text)

    def test_everything_declined_is_not_defaulted(self):
        request = parse_transcript("We don't need the pre-authorization letters.")
        self.assertEqual((request.asks, request.declined, request.defaulted), ((), ("preauth_letters",), False))

    def test_named_insurers(self):
        self.assertEqual(parse_transcript("Prepare the pre-auth letters for Insurer1 only.").insurers_named, ("Insurer1",))
        request = parse_transcript("Prepare the pre-auth letters for both insurers.")
        self.assertTrue(request.all_insurers)
        self.assertEqual(request.insurers_named, ())
        self.assertEqual(parse_transcript("Draft the pre-auth letters for Plan B please.").insurers_named, ("Plan B",))
        self.assertEqual(parse_transcript("We plan to go ahead. Draft the pre-auth letters.").insurers_named, ())

    def test_never_raises_whatever_the_input(self):
        for text in (None, 5, b"bytes", [], {}, "x" * 100_000, "pays first " * 5000, "\x00\x01 ??", "₹" * 50,
                     "pre-auth " * 3000, "名前 保険 支払い", "\n\n\n"):
            request = parse_transcript(text)
            self.assertIsInstance(request, TranscriptRequest)
            self.assertTrue(set(request.asks) <= set(ASKS))

    def test_a_long_message_is_parsed_quickly(self):
        import time
        started = time.perf_counter()
        parse_transcript(("how much will we owe? which plan pays first? " + "word " * 200 + ". ") * 400)
        self.assertLess(time.perf_counter() - started, 2.0)

    def test_the_request_is_a_plain_value(self):
        request = parse_transcript(SAMPLE)
        self.assertEqual(request, parse_transcript(SAMPLE))
        self.assertTrue(request.wants("out_of_pocket"))
        self.assertFalse(parse_transcript("Which plan pays first?").wants("out_of_pocket"))


class AnswerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result, cls.report, cls.outs = outs()

    def test_it_answers_who_pays_first_from_the_engine(self):
        facts = answer(self.outs, "payment_order").facts["order"]
        by_code_ = {r.code: r for r in self.result.evaluation.lines}
        aarav = facts[AARAV][0]
        self.assertEqual((aarav["first"], aarav["second"]), (by_code_["29888"].primary.plan, by_code_["29888"].secondary.plan))
        self.assertEqual(sorted(aarav["codes"]), ["29881", "29888"])
        priya = facts[PRIYA][0]
        self.assertEqual((priya["first"], priya["second"]), ("A", "B"))
        self.assertEqual((aarav["first"], aarav["second"]), ("B", "A"))

    def test_it_answers_what_each_patient_may_owe_from_the_engine(self):
        facts = answer(self.outs, "out_of_pocket").facts
        totals = self.result.evaluation.totals
        self.assertEqual(facts["owe"], {AARAV: totals[AARAV]["patient"], PRIYA: totals[PRIYA]["patient"]})
        self.assertEqual((facts["owe"][AARAV], facts["owe"][PRIYA], facts["household"]), (19_000 * R, 3_100 * R, 22_100 * R))

    def test_it_answers_which_letters_are_needed(self):
        facts = answer(self.outs, "preauth_letters").facts
        self.assertEqual({(n["plan"], n["member"], tuple(n["codes"])) for n in facts["needed"]},
                         {("A", AARAV, ("29888", "29881")), ("B", AARAV, ("29888", "29881"))})
        self.assertEqual(facts["no_letter_needed"], [{"member": PRIYA, "code": "PT-AGGREGATE"}])
        self.assertEqual(sorted(l.plan for l in self.outs["letters"]), ["A", "B"])
        self.assertEqual({(n["plan"], n["member"]) for n in facts["needed"]}, {(l.plan, l.member) for l in self.outs["letters"]})

    def test_the_answers_are_written_in_the_order_asked(self):
        self.assertEqual([a.ask for a in self.outs["answers"]], list(ALL))
        text = self.outs["response"]
        self.assertLess(text.index("## Who pays first"), text.index("## What you may owe"))
        self.assertLess(text.index("## What you may owe"), text.index("## Pre-authorization letters"))
        reordered = build_outputs(run(transcript="How much will we owe? Then draft the pre-auth letters. And who pays first?"))[1]["response"]
        self.assertLess(reordered.index("## What you may owe"), reordered.index("## Pre-authorization letters"))
        self.assertLess(reordered.index("## Pre-authorization letters"), reordered.index("## Who pays first"))

    def test_the_response_quotes_what_was_asked(self):
        text = self.outs["response"]
        self.assertIn("> Can you help us figure out which plan pays first for my surgery and her bills?", text)
        self.assertIn("> How much will we actually have to pay out of our own pocket?", text)

    def test_the_response_and_the_audio_say_the_same_things(self):
        for answer_ in self.outs["answers"]:
            for sentence in answer_.spoken:
                self.assertIn(outputs.speakable(sentence), self.outs["audio"])
            for sentence in answer_.written:
                self.assertIn(sentence, self.outs["response"])

    def test_every_amount_in_the_answers_matches_the_engine(self):
        written = outputs.money_tokens(self.outs["response"])
        allowed = self.report.amounts()
        self.assertLessEqual(set(written), allowed)
        self.assertIn(19_000 * R, written)
        self.assertIn(3_100 * R, written)
        self.assertIn(19_000 * R, spoken_amounts(self.outs["audio"]))
        self.assertIn(3_100 * R, spoken_amounts(self.outs["audio"]))
        self.assertIn(22_100 * R, spoken_amounts(self.outs["audio"]))

    def test_conditional_estimates_are_labelled_in_the_response_and_the_audio(self):
        self.assertIn("CONDITIONAL ESTIMATE - not final", self.outs["response"])
        self.assertIn("Everything below is a conditional estimate", self.outs["response"])
        self.assertTrue(self.outs["audio"].startswith("This is a conditional estimate."))
        self.assertIn("would pay an estimated", self.outs["audio"])
        self.assertNotRegex(self.outs["response"] + self.outs["audio"], r"(?i)\bapproved\b|\bguarantee")

    def test_the_answers_state_what_they_depend_on(self):
        self.assertIn("The surgery date is assumed to be 15 December 2026", self.outs["response"])
        self.assertIn("It must be confirmed before anything is final", self.outs["response"])

    def test_verification_passes(self):
        self.assertEqual(verify_outputs(self.report, self.outs), [])

    def test_the_transcript_is_part_of_the_result_fingerprint(self):
        other = run(transcript="Just tell me how much we will owe.")
        self.assertNotEqual(self.result.digest, other.digest)
        self.assertEqual(self.result.digest, run().digest)


class ParaphraseTests(unittest.TestCase):
    def test_every_paraphrase_gets_the_same_answers_as_the_sample(self):
        _, _, base = outs()
        for name, text in PARAPHRASES.items():
            _, report, got = outs(transcript=text)
            self.assertEqual({a.ask: a.facts for a in got["answers"]}, {a.ask: a.facts for a in base["answers"]}, name)
            self.assertEqual([l.filename for l in got["letters"]], [l.filename for l in base["letters"]], name)
            self.assertEqual(verify_outputs(report, got), [], name)

    def test_the_answers_hold_the_correct_figures_for_every_paraphrase(self):
        for name, text in PARAPHRASES.items():
            _, _, got = outs(transcript=text)
            facts = answer(got, "out_of_pocket").facts
            self.assertEqual((facts["owe"][AARAV], facts["owe"][PRIYA], facts["household"]),
                             (19_000 * R, 3_100 * R, 22_100 * R), name)
            order = answer(got, "payment_order").facts["order"]
            self.assertEqual((order[AARAV][0]["first"], order[PRIYA][0]["first"]), ("B", "A"), name)
            self.assertEqual({n["plan"] for n in answer(got, "preauth_letters").facts["needed"]}, {"A", "B"}, name)

    def test_the_audio_names_the_same_amounts_for_every_paraphrase(self):
        base = spoken_amounts(outs()[2]["audio"])
        for name, text in PARAPHRASES.items():
            self.assertEqual(spoken_amounts(outs(transcript=text)[2]["audio"]), base, name)


class SubsetTests(unittest.TestCase):
    def test_only_the_amount_question_answers_only_that(self):
        result, report, got = outs(transcript="Just tell me how much we will owe.")
        self.assertEqual([a.ask for a in got["answers"]], ["out_of_pocket"])
        self.assertNotIn("## Who pays first", got["response"])
        self.assertNotIn("## Pre-authorization letters", got["response"])
        self.assertNotIn("pays first", got["audio"])
        self.assertIn("would pay an estimated nineteen thousand rupees", got["audio"])
        self.assertEqual(verify_outputs(report, got), [])

    def test_only_the_order_question_gives_no_amounts_in_the_answer(self):
        _, report, got = outs(transcript="Which insurer pays first?")
        self.assertEqual([a.ask for a in got["answers"]], ["payment_order"])
        self.assertEqual(spoken_amounts(got["audio"]), [])
        self.assertNotIn("out of pocket", got["audio"])
        self.assertEqual(verify_outputs(report, got), [])
        # the written breakdown still carries every figure, whatever was asked
        self.assertIn("₹19,000", got["breakdown"])

    def test_letters_not_asked_for_are_still_drafted_and_mentioned(self):
        _, _, got = outs(transcript="How much will we owe?")
        self.assertEqual(len(got["letters"]), 2)
        self.assertIn("I also prepared two draft pre-authorization letters", got["audio"])
        self.assertNotIn("## Pre-authorization letters", got["response"])

    def test_declined_letters_are_not_drafted(self):
        text = "Which plan goes first? How much will we owe? No need for any pre-authorization letters right now."
        result, report, got = outs(transcript=text)
        self.assertEqual(got["letters"], [])
        self.assertEqual([a.ask for a in got["answers"]], ["payment_order", "out_of_pocket"])
        self.assertEqual(len(got["letters_needed"]), 2)  # the need is known, the drafting is not done
        self.assertIn("You said you do not need the pre-authorization letters, so I left that out.", got["audio"])
        self.assertIn("You said you do not need: preauth letters. I left it out.", got["response"])
        self.assertNotIn("I prepared", got["audio"])
        self.assertIn("You said you do not need the pre-authorization letters, so none were drafted.", report.letters_not_drafted)
        self.assertEqual(verify_outputs(report, got), [])

    def test_a_declined_order_question_is_left_out(self):
        _, report, got = outs(transcript="I don't care who pays first. How much do we pay?")
        self.assertEqual([a.ask for a in got["answers"]], ["out_of_pocket"])
        self.assertNotIn("pays first", got["audio"])
        self.assertEqual(verify_outputs(report, got), [])

    def test_nothing_recognised_answers_everything_and_says_so(self):
        _, report, got = outs(transcript="Hello, can you help?")
        self.assertEqual([a.ask for a in got["answers"]], list(ALL))
        self.assertIn("I could not tell which question was asked, so every question is answered below.", got["audio"])
        self.assertIn("_I could not tell which question was asked", got["response"])
        self.assertEqual(verify_outputs(report, got), [])

    def test_an_unreadable_transcript_is_also_answered_in_full(self):
        _, report, got = outs(drop=("transcript",))
        self.assertEqual([a.ask for a in got["answers"]], list(ALL))
        self.assertIn("could not be read", got["response"])
        self.assertEqual(verify_outputs(report, got), [])


class LetterScopeTests(unittest.TestCase):
    def test_letters_only_for_the_named_insurer(self):
        _, report, got = outs(transcript="Please prepare the pre-authorization letters for Insurer1 only.")
        self.assertEqual([l.plan for l in got["letters"]], ["A"])
        facts = answer(got, "preauth_letters").facts
        self.assertEqual({n["plan"] for n in facts["needed"]}, {"A"})
        self.assertIn("a letter is needed for Insurer1 (Plan A)", got["response"])
        self.assertNotIn("Insurer2 (Plan B)", answer(got, "preauth_letters").written[2])
        self.assertEqual(verify_outputs(report, got), [])

    def test_a_plan_can_be_named_by_its_plan_id(self):
        _, _, got = outs(transcript="Prepare the pre-auth letters for Plan B.")
        self.assertEqual([l.plan for l in got["letters"]], ["B"])

    def test_both_named_gives_both(self):
        _, _, got = outs(transcript="Prepare the pre-auth letters for Insurer1 and Insurer2.")
        self.assertEqual(sorted(l.plan for l in got["letters"]), ["A", "B"])

    def test_both_insurers_gives_both_even_when_one_is_named_in_passing(self):
        _, _, got = outs(transcript="Prepare the pre-auth letters for both insurers. Insurer1 is mine.")
        self.assertEqual(sorted(l.plan for l in got["letters"]), ["A", "B"])

    def test_an_unknown_insurer_is_reported_and_everyone_else_is_still_served(self):
        _, report, got = outs(transcript="Prepare the pre-auth letters for Insurer9.")
        self.assertEqual(sorted(l.plan for l in got["letters"]), ["A", "B"])
        self.assertIn("I could not match 'Insurer9' to either insurer.", got["response"])
        _, _, got = outs(transcript="Prepare the pre-auth letters for Insurer1 and Insurer9.")
        self.assertEqual([l.plan for l in got["letters"]], ["A"])
        self.assertIn("I could not match 'Insurer9'", got["response"])

    def test_a_procedure_needing_no_authorization_is_explained_not_omitted(self):
        _, _, got = outs()
        self.assertIn("Priya Sen's physical therapy needs no pre-authorization.", answer(got, "preauth_letters").written)

    def test_an_approved_authorization_is_explained(self):
        def approve(data):
            for plan in ("A", "B"):
                for code in ("29888", "29881"):
                    row(data, "authorizations", plan=plan, code=code)["status"] = "approved"
        result = run(mutate=approve)
        report, got = build_outputs(result)
        facts = answer(got, "preauth_letters").facts
        self.assertEqual((facts["needed"], got["letters"]), ([], []))
        self.assertIn("is already approved at Insurer1 (Plan A), so no letter is needed there.", got["response"])
        self.assertNotIn("is still pending with", got["response"])
        self.assertNotIn("No pre-authorization letters are needed.", got["response"])
        self.assertEqual(verify_outputs(report, got), [])

    def test_pending_note_reflects_the_status_of_each_plan_and_code(self):
        _, _, baseline = outs()
        self.assertIn("is still pending with Insurer1 (Plan A) and Insurer2 (Plan B).", baseline["response"])

        def mixed(data):
            for code in ("29888", "29881"):
                row(data, "authorizations", plan="A", code=code)["status"] = "approved"
            row(data, "authorizations", plan="B", code="29881")["status"] = None
        _, got = build_outputs(run(mutate=mixed))
        notes = [line for line in got["response"].splitlines() if "is still pending with" in line]
        self.assertEqual(notes, ["- Pre-authorization for Aarav Sen's CPT 29888 is still pending with Insurer2 (Plan B)."])

    def test_an_unknown_requirement_is_reported_not_guessed(self):
        def forget(data):
            data["authorizations"] = [a for a in data["authorizations"] if a["code"] != "29888"]
        report, got = build_outputs(run(mutate=forget))
        self.assertEqual(verify_outputs(report, got), [])
        self.assertIn("I could not tell whether Insurer1 (Plan A) requires pre-authorization for Aarav Sen's CPT 29888.", got["response"])
        self.assertEqual({tuple(n["codes"]) for n in answer(got, "preauth_letters").facts["needed"]}, {("29881",)})


class HoldAnswerTests(unittest.TestCase):
    def test_a_missing_surgery_date_is_said_plainly_for_every_question(self):
        result, report, got = outs(options=HandoffOptions())
        self.assertEqual(report.status, HOLD)
        for ask in ALL:
            text = " ".join(answer(got, ask).written)
            self.assertIn("Aarav Sen", text, ask)
            self.assertRegex(text, r"I cannot (say|give)", ask)
            self.assertIn("no surgery date", text, ask)
        facts = {a.ask: a.facts for a in got["answers"]}
        self.assertEqual(facts["out_of_pocket"]["owe"], {AARAV: None, PRIYA: 3_100 * R})
        self.assertIsNone(facts["out_of_pocket"]["household"])
        self.assertEqual(facts["payment_order"]["held"], [AARAV])
        self.assertEqual(facts["preauth_letters"]["held"], [AARAV])
        self.assertIn("I cannot give a total out of pocket amount until everything on hold is resolved.", got["audio"])
        self.assertEqual(verify_outputs(report, got), [])

    def test_the_person_who_is_resolved_is_still_answered(self):
        _, _, got = outs(options=HandoffOptions())
        self.assertIn("Priya Sen would pay an estimated ₹3,100 out of pocket.", got["response"])
        self.assertIn("For Priya Sen's physical therapy, Insurer1 (Plan A) pays first and Insurer2 (Plan B) pays second.", got["response"])
        self.assertNotIn("₹19,000", got["response"])
        self.assertNotIn("₹2,48,000", got["response"])
        self.assertIn("ON HOLD", got["response"])

    def test_a_contradicting_mri_holds_the_answer_for_that_person(self):
        mri = "MRI knee report\nPatient: Aarav Sen\nNo evidence of ACL tear.\nMedial meniscus tear.\n"
        _, report, got = outs(mri=mri)
        self.assertIsNone(answer(got, "out_of_pocket").facts["owe"][AARAV])
        self.assertIn("contradicts the procedure", " ".join(answer(got, "out_of_pocket").written))
        self.assertEqual(got["letters"], [])
        self.assertEqual(verify_outputs(report, got), [])


class DataDrivenAnswerTests(unittest.TestCase):
    def test_renamed_people_and_insurers_are_named_in_the_answers(self):
        def rename(data):
            for member in data["members"]:
                member["name"] = {"Aarav Sen": "Rohan Mehta", "Priya Sen": "Anita Rao"}[member["name"]]
            for plan in data["plans"]:
                plan["insurer"] = {"Insurer1": "Alpha Health", "Insurer2": "Beta Care"}[plan["insurer"]]
        docs = {role: text.replace("Aarav Sen", "Rohan Mehta").replace("Priya Sen", "Anita Rao") for role, text in DOCS.items()}
        docs["transcript"] = docs["transcript"].replace("Insurer1", "Alpha Health").replace("Insurer2", "Beta Care")
        result = run(mutate=rename, **docs)
        report, got = build_outputs(result)
        self.assertIn("For Rohan Mehta's CPT 29888 and CPT 29881, Beta Care (Plan B) pays first and Alpha Health (Plan A) pays second.", got["response"])
        self.assertIn("Anita Rao would pay an estimated ₹3,100 out of pocket.", got["response"])
        self.assertNotIn("Aarav", got["response"] + got["audio"])
        self.assertEqual(verify_outputs(report, got), [])

    def test_a_changed_deductible_changes_the_answer_through_the_data(self):
        result = run(mutate=lambda d: row(d, "terms", member=AARAV, plan="B").update(deductible_remaining="0"))
        report, got = build_outputs(result)
        facts = answer(got, "out_of_pocket").facts
        self.assertEqual(facts["owe"][AARAV], 17_400 * R)
        self.assertEqual(facts["household"], (17_400 + 3_100) * R)
        self.assertIn(17_400 * R, spoken_amounts(got["audio"]))
        self.assertEqual(verify_outputs(report, got), [])

    def test_a_flipped_role_flips_who_pays_first(self):
        def flip(data):
            row(data, "enrollments", member=AARAV, plan="B")["role"] = "dependent"
            row(data, "enrollments", member=AARAV, plan="A")["role"] = "employee"
        report, got = build_outputs(run(mutate=flip))
        self.assertEqual(answer(got, "payment_order").facts["order"][AARAV][0]["first"], "A")
        self.assertIn("Insurer1 (Plan A) pays first and Insurer2 (Plan B) pays second", got["response"])
        self.assertEqual(verify_outputs(report, got), [])

    def test_a_single_plan_member_is_not_given_a_second_payer(self):
        def one_plan(data):
            data["enrollments"] = [e for e in data["enrollments"] if not (e["member"] == AARAV and e["plan"] == "A")]
        _, got = build_outputs(run(mutate=one_plan))
        self.assertIn("Insurer2 (Plan B) is the only plan, so it pays.", got["response"])
        self.assertEqual(answer(got, "payment_order").facts["order"][AARAV][0]["second"], None)


class TamperedAnswerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result, cls.report, cls.outs = outs()

    def problems(self, **changes):
        return verify_outputs(self.report, dict(self.outs, **changes))

    def test_a_missing_answer_sentence_is_caught(self):
        text = self.outs["response"].replace("Aarav Sen would pay an estimated ₹19,000 out of pocket.", "")
        self.assertTrue(any("response" in p for p in self.problems(response=text)))

    def test_a_wrong_amount_in_the_response_is_caught(self):
        text = self.outs["response"].replace("estimated ₹19,000", "estimated ₹1,900")
        self.assertTrue(self.problems(response=text))

    def test_a_swapped_payer_in_the_response_is_caught(self):
        text = self.outs["response"].replace(
            "Insurer2 (Plan B) pays first and Insurer1 (Plan A) pays second", "Insurer1 (Plan A) pays first and Insurer2 (Plan B) pays second")
        self.assertTrue(any("response" in p and "pays first" in p for p in self.problems(response=text)))

    def test_a_swapped_payer_in_the_audio_is_caught(self):
        text = self.outs["audio"].replace("Insurer2, Plan B pays first and Insurer1, Plan A pays second",
                                          "Insurer1, Plan A pays first and Insurer2, Plan B pays second", 1)
        self.assertTrue(any("audio" in p for p in self.problems(audio=text, transcript=text + self.report.fingerprint)))

    def test_a_wrong_spoken_total_is_caught(self):
        text = self.outs["audio"].replace("twenty-two thousand one hundred rupees", "twenty-two thousand rupees")
        self.assertTrue(any("audio" in p for p in self.problems(audio=text, transcript=text + self.report.fingerprint)))

    def test_a_response_without_the_status_is_caught(self):
        text = re.sub("(?i)conditional estimate", "estimate", self.outs["response"])
        self.assertTrue(any("response" in p and "conditional estimate" in p for p in self.problems(response=text)))

    def test_a_response_without_the_result_reference_is_caught(self):
        text = self.outs["response"].replace(self.report.fingerprint, "x")
        self.assertTrue(any("response" in p and "result reference" in p for p in self.problems(response=text)))

    def test_a_claim_of_approval_in_the_response_is_caught(self):
        self.assertTrue(any("unsupported claim" in p for p in self.problems(response=self.outs["response"] + "\nThe surgery is approved.")))


if __name__ == "__main__":
    unittest.main()
