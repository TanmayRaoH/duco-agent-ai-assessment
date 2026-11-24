"""Edge-case tests for the JSON loader, formatting and CLI in duco.mock_data."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from support import BASE, FIXTURES, R, data, final_data, lines_of, request_from_dict, row  # noqa: E402
from duco.cob import CONDITIONAL, HOLD, evaluate, inr  # noqa: E402
from duco.mock_data import load_request, paise, render  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


class PaiseParsingTests(unittest.TestCase):
    def test_valid_amounts(self):
        cases = {
            "0": 0, "0.5": 50, "0.05": 5, "1,000": 100_000, "3,50,000": 35_000_000, " 5 ": 500,
            "-5": -500, "+5": 500, 5: 500, 5.25: 525, "1000.05": 100_005, "5.0": 500, "30,000,000": 3_000_000_000,
            "1,00,00,000": 1_000_000_000,
        }
        for raw, expected in cases.items():
            self.assertEqual(paise(raw), expected, raw)

    def test_invalid_amounts(self):
        for raw in ("", "abc", None, "NaN", "Infinity", "-Infinity", "1.005", "0.001", "1.2.3", True, [], "₹5",
                    "5 rupees", "1e3", "1E3", "1_000", "3,5,0", "30,00", "1,2,3", ",", "30,,000", ",000", "5.",
                    ".5", "١٢٣", "3,50,0000", "--5", float("nan"), float("inf"), 1e22, {}):
            with self.assertRaises(ValueError, msg=repr(raw)):
                paise(raw)

    def test_float_noise_is_rejected_not_rounded(self):
        with self.assertRaises(ValueError):
            paise(0.1 + 0.2)

    def test_misplaced_separators_cannot_change_the_amount(self):
        # "3,5,0" used to load as 350 rupees. It must be rejected, never reinterpreted.
        with self.assertRaises(ValueError):
            paise("3,5,0")


class LoaderTests(unittest.TestCase):
    def test_fixture_file_is_internally_consistent(self):
        d = data()
        line_ids = {l["line_id"] for l in d["lines"]}
        for line_id in line_ids:
            plans = sorted(c["plan"] for c in d["coverage"] if c["line_id"] == line_id)
            self.assertEqual(plans, ["A", "B"], line_id)
        for line in d["lines"]:
            for plan in ("A", "B"):
                self.assertEqual(len([a for a in d["authorizations"] if a["plan"] == plan and a["code"] == line["code"]]), 1)
        for member in ("Aarav", "Priya"):
            self.assertEqual(sorted(e["role"] for e in d["enrollments"] if e["member"] == member), ["dependent", "employee"])
            self.assertEqual(len([t for t in d["terms"] if t["member"] == member]), 2)

    def test_load_request_reads_a_file_with_a_bom(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "scenario.json"
            path.write_bytes(b"\xef\xbb\xbf" + json.dumps(BASE).encode("utf-8"))
            self.assertEqual(len(load_request(path).lines), 3)

    def test_unreadable_files_raise(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(FileNotFoundError):
                load_request(Path(folder) / "missing.json")
            bad = Path(folder) / "bad.json"
            bad.write_text("{not json", encoding="utf-8")
            with self.assertRaises(json.JSONDecodeError):
                load_request(bad)

    def test_malformed_scenarios_never_yield_a_result(self):
        mutations = [
            lambda d: d.pop("lines"), lambda d: d.pop("terms"), lambda d: d.pop("coverage"), lambda d: d.pop("enrollments"),
            lambda d: d["terms"][0].pop("share_percent"), lambda d: d["terms"][0].pop("deductible_remaining"),
            lambda d: d["lines"][0].pop("billed"), lambda d: d["lines"][0].update(service_date="15/12/2026"),
            lambda d: d["lines"][0].update(service_date="2026-02-30"), lambda d: d["lines"][0].update(billed="10.001"),
            lambda d: d["lines"][0].update(billed=None), lambda d: d["terms"][0].update(share_percent="abc"),
            lambda d: d["terms"][0].update(period_start="soon"), lambda d: d["enrollments"][0].pop("start"),
        ]
        for mutate in mutations:
            d = data()
            mutate(d)
            with self.assertRaises((KeyError, ValueError, TypeError)):
                request_from_dict(d)

    def test_missing_field_raises_a_clear_value_error_naming_the_row(self):
        d = data()
        d["terms"][0].pop("share_percent")
        with self.assertRaisesRegex(ValueError, r"terms\[0\].*share_percent"):
            request_from_dict(d)
        d = data()
        d.pop("lines")
        with self.assertRaisesRegex(ValueError, "lines"):
            request_from_dict(d)
        d = data()
        d["lines"] = "not a list"
        with self.assertRaises(ValueError):
            request_from_dict(d)
        d = data()
        d["coverage"][1] = "not a row"
        with self.assertRaisesRegex(ValueError, r"coverage\[1\]"):
            request_from_dict(d)

    def test_dates_must_be_strict_iso(self):
        for bad in ("20261215", "2026-W51-2", "2026-12-15T00:00", "15-12-2026", "2026-1-5", 20261215, None, ""):
            d = data()
            row(d, "lines", line_id="priya-pt")["service_date"] = bad
            with self.assertRaises(ValueError, msg=repr(bad)):
                request_from_dict(d)

    def test_identifiers_must_be_non_empty_text(self):
        for field, bad in (("line_id", ""), ("member", None), ("code", 29888), ("service_id", 7), ("service_id", ""),
                           ("service_id_source", 7), ("service_id_source", "")):
            d = data()
            row(d, "lines", line_id="priya-pt").update(service_id="INV-1", service_id_source="clinic")
            row(d, "lines", line_id="priya-pt")[field] = bad
            with self.assertRaises(ValueError, msg=(field, bad)):
                request_from_dict(d)

    def test_service_id_is_loaded_and_optional(self):
        d = data()
        row(d, "lines", line_id="priya-pt").update(service_id="INV-1/line-2", service_id_source="clinic-billing")
        request = request_from_dict(d)
        loaded = next(l for l in request.lines if l.line_id == "priya-pt")
        self.assertEqual((loaded.service_id, loaded.service_id_source), ("INV-1/line-2", "clinic-billing"))
        self.assertEqual((request_from_dict(data()).lines[0].service_id, request_from_dict(data()).lines[0].service_id_source),
                         (None, None))

    def test_values_that_load_but_are_invalid_hold_the_line(self):
        cases = {
            "negative billed": lambda d: row(d, "lines", line_id="priya-pt").update(billed="-5"),
            "zero billed": lambda d: row(d, "lines", line_id="priya-pt").update(billed="0"),
            "share above 100": lambda d: row(d, "terms", member="Priya", plan="A").update(share_percent="100.01"),
            "negative share": lambda d: row(d, "terms", member="Priya", plan="A").update(share_percent="-1"),
            "negative deductible": lambda d: row(d, "terms", member="Priya", plan="A").update(deductible_remaining="-1"),
            "negative limit": lambda d: row(d, "terms", member="Priya", plan="A").update(limit_remaining="-1"),
            "negative allowed": lambda d: row(d, "coverage", line_id="priya-pt", plan="A").update(allowed="-1"),
            "negative write-off": lambda d: row(d, "lines", line_id="priya-pt").update(write_off="-1"),
            "bad basis": lambda d: row(d, "lines", line_id="priya-pt").update(write_off_basis="maybe"),
        }
        for name, mutate in cases.items():
            d = data()
            mutate(d)
            self.assertEqual(lines_of(d)["priya-pt"].status, HOLD, name)

    def test_unknown_fields_are_ignored_and_typos_fail_safe(self):
        d = data()
        d["unexpected"] = 1
        row(d, "lines", line_id="priya-pt")["note"] = "ignored"
        self.assertEqual(lines_of(d)["priya-pt"].status, CONDITIONAL)
        typo = data()
        row(typo, "lines", line_id="priya-pt").pop("write_off")
        row(typo, "lines", line_id="priya-pt")["write_of"] = "0"
        self.assertEqual(lines_of(typo)["priya-pt"].status, HOLD)
        typo = data()
        row(typo, "coverage", line_id="priya-pt", plan="A").pop("covered")
        self.assertEqual(lines_of(typo)["priya-pt"].status, HOLD)
        typo = data()
        row(typo, "authorizations", plan="A", code="29888").pop("required")
        self.assertIn("unknown", " ".join(lines_of(typo)["aarav-29888"].conditions))

    def test_share_percent_accepts_decimals(self):
        d = data()
        row(d, "terms", member="Priya", plan="A")["share_percent"] = "90.5"
        self.assertEqual(lines_of(d)["priya-pt"].primary.payment, 22_625 * R)  # 25,000 * 0.905

    def test_json_strings_are_never_read_as_booleans(self):
        """A string "false" is truthy in Python. It used to make an excluded line pay out."""
        cases = [
            ("coverage", dict(line_id="priya-pt", plan="A"), "covered", ["false", "true", "False", "no", "0", 0, 1, ""]),
            ("lines", dict(line_id="priya-pt"), "code_confirmed", ["false", "true", "yes", 0, 1, None]),
            ("authorizations", dict(plan="A", code="PT-AGGREGATE"), "required", ["false", "true", 0, 1, ""]),
        ]
        for section, match, field, bad_values in cases:
            for bad in bad_values:
                d = data()
                row(d, section, **match)[field] = bad
                with self.assertRaises(ValueError, msg=(field, bad)):
                    request_from_dict(d)

    def test_real_booleans_and_null_are_accepted(self):
        d = data()
        row(d, "coverage", line_id="priya-pt", plan="A").update(covered=False, allowed=None)
        row(d, "coverage", line_id="priya-pt", plan="B")["covered"] = None
        row(d, "authorizations", plan="A", code="PT-AGGREGATE")["required"] = None
        row(d, "lines", line_id="priya-pt")["code_confirmed"] = True
        self.assertEqual(lines_of(d)["priya-pt"].status, HOLD)  # unknown secondary coverage holds

    def test_excluded_line_with_a_string_flag_never_reaches_the_engine(self):
        d = data()
        row(d, "coverage", line_id="priya-pt", plan="A")["covered"] = "false"
        with self.assertRaises(ValueError):
            lines_of(d)


class InrFormattingTests(unittest.TestCase):
    def test_grouping(self):
        cases = {
            0: "₹0", 99: "₹0.99", 100: "₹1", 100_000: "₹1,000", 9_999_900: "₹99,999", 10_000_000: "₹1,00,000",
            12_345_678: "₹1,23,456.78", 99_999_900: "₹9,99,999", 1_000_000_000: "₹1,00,00,000",
            -500: "-₹5", -12_345_678: "-₹1,23,456.78", 5: "₹0.05", 10: "₹0.10",
        }
        for paise_value, expected in cases.items():
            self.assertEqual(inr(paise_value), expected, paise_value)


class RenderAndCliTests(unittest.TestCase):
    def test_render_baseline(self):
        text = render(evaluate(load_request(FIXTURES / "mock_insurers.json")))
        self.assertIn("Overall status: conditional_estimate", text)
        self.assertIn("Aarav total: write-off ₹30,000, primary ₹3,20,000, secondary ₹81,000, patient ₹19,000", text)
        self.assertIn("Priya total: write-off ₹0, primary ₹22,500, secondary ₹4,400, patient ₹3,100", text)
        self.assertIn("pending", text)
        self.assertNotIn("final_ready", text)

    def test_render_hold_shows_reason_and_no_numbers_for_the_held_line(self):
        d = data()
        row(d, "lines", line_id="priya-pt").pop("write_off")
        text = render(evaluate(request_from_dict(d)))
        self.assertIn("HOLD: Provider write-off is missing", text)
        self.assertNotIn("Priya total", text)
        priya_block = text.split("priya-pt")[1].split("aarav")[0]
        self.assertNotIn("patient owes", priya_block)

    def test_cli_runs_the_fixture(self):
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        done = subprocess.run([sys.executable, "-m", "duco.mock_data", str(FIXTURES / "mock_insurers.json")],
                              cwd=ROOT, capture_output=True, text=True, encoding="utf-8", env=env)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("Aarav total", done.stdout)

    def test_cli_does_not_crash_on_a_legacy_code_page_and_prints_plain_inr(self):
        """It used to raise UnicodeEncodeError for the rupee sign when output was piped on Windows."""
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONUTF8",)}
        env["PYTHONIOENCODING"] = "ascii"
        done = subprocess.run([sys.executable, "-m", "duco.mock_data", str(FIXTURES / "mock_insurers.json")],
                              cwd=ROOT, capture_output=True, env=env)
        self.assertEqual(done.returncode, 0, done.stderr.decode("utf-8", "replace")[-300:])
        text = done.stdout.decode("ascii")
        self.assertIn("Aarav total: write-off INR 30,000, primary INR 3,20,000, secondary INR 81,000, patient INR 19,000", text)

    def test_cli_does_not_crash_on_names_the_console_cannot_encode(self):
        d = data()
        for section in ("enrollments", "terms", "lines"):
            for r in d[section]:
                r["member"] = "名前" if r["member"] == "Priya" else r["member"]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "unicode.json"
            path.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
            env = dict(os.environ, PYTHONIOENCODING="ascii")
            done = subprocess.run([sys.executable, "-m", "duco.mock_data", str(path)], cwd=ROOT,
                                  capture_output=True, env=env)
        self.assertEqual(done.returncode, 0, done.stderr.decode("utf-8", "replace")[-300:])

    def test_cli_reports_bad_input_without_a_traceback(self):
        with tempfile.TemporaryDirectory() as folder:
            bad = data()
            bad["lines"][0]["billed"] = "3,5,0"
            path = Path(folder) / "bad.json"
            path.write_text(json.dumps(bad), encoding="utf-8")
            done = subprocess.run([sys.executable, "-m", "duco.mock_data", str(path)], cwd=ROOT,
                                  capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(done.returncode, 1)
        self.assertIn("error:", done.stderr)
        self.assertNotIn("Traceback", done.stderr)
        self.assertEqual(done.stdout, "")

    def test_cli_fails_on_a_missing_file(self):
        done = subprocess.run([sys.executable, "-m", "duco.mock_data", "nope.json"], cwd=ROOT,
                              capture_output=True, text=True, encoding="utf-8")
        self.assertNotEqual(done.returncode, 0)

    def test_cli_requires_an_argument(self):
        done = subprocess.run([sys.executable, "-m", "duco.mock_data"], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(done.returncode, 2)


if __name__ == "__main__":
    unittest.main()
