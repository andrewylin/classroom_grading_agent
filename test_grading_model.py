import csv
import json
import os
import sys
import tempfile
import unittest
from typing import cast
from unittest import mock

import calibrate
import calibration_store
import grader
import pipeline
import report_writer
from classroom_client import ClassroomClient
from drive_client import DriveClient
from grader import _build_prompt, _build_schema, make_fallback_rubric, validate_rubric
from models import CriterionScore, GradeResult, Rubric, RubricCriterion, RubricLevel, Submission
from pipeline import sort_submissions_by_student_first_name


class GradingModelTests(unittest.TestCase):
    def test_schema_includes_criterion_justification(self):
        rubric = Rubric(
            id="rubric-1",
            course_id="course-1",
            coursework_id="cw-1",
            criteria=[
                RubricCriterion(
                    id="c1",
                    title="Title",
                    description="Desc",
                    levels=[RubricLevel(score=0, title="Low", description=""), RubricLevel(score=4, title="High", description="")],
                )
            ],
        )
        schema = _build_schema(rubric)
        self.assertIn("justification", schema["properties"]["criteria"]["properties"]["c1"]["properties"])

    def test_prompt_truncates_long_essays(self):
        rubric = Rubric(
            id="rubric-1",
            course_id="course-1",
            coursework_id="cw-1",
            criteria=[
                RubricCriterion(
                    id="c1",
                    title="Title",
                    description="Desc",
                    levels=[RubricLevel(score=0, title="Low", description=""), RubricLevel(score=4, title="High", description="")],
                )
            ],
        )
        prompt = _build_prompt(
            rubric,
            "Essay",
            "Write an essay",
            "A" * 50000,
            calibration_examples=[],
        )
        self.assertIn("[truncated", prompt)
        self.assertLess(len(prompt), 25000)

    def test_zero_point_rubric_is_rejected(self):
        rubric = Rubric(
            id="rubric-1",
            course_id="course-1",
            coursework_id="cw-1",
            criteria=[
                RubricCriterion(
                    id="c1",
                    title="Title",
                    description="Desc",
                    levels=[RubricLevel(score=0, title="Low", description=""), RubricLevel(score=0, title="High", description="")],
                )
            ],
        )
        with self.assertRaises(ValueError):
            validate_rubric(rubric)

    def test_fallback_rubric_uses_assignment_max_points(self):
        rubric = make_fallback_rubric(15)
        self.assertEqual(15, rubric.max_total)
        self.assertEqual(15, rubric.criteria[0].max_score)

    def test_list_courses_filters_out_archived_courses(self):
        class FakeListCall:
            def execute(self):
                return {"courses": [{"id": "a", "courseState": "ARCHIVED"}, {"id": "b", "courseState": "ACTIVE"}], "nextPageToken": None}

        class FakeCourses:
            def list(self, pageSize, pageToken=None, courseStates=None):
                self.last_states = courseStates
                return FakeListCall()

        class FakeService:
            def __init__(self):
                self.courses_obj = FakeCourses()

            def courses(self):
                return self.courses_obj

        client = ClassroomClient.__new__(ClassroomClient)
        client.service = FakeService()
        courses = client.list_courses()
        self.assertEqual(["b"], [c["id"] for c in courses])
        self.assertEqual(["ACTIVE"], client.service.courses_obj.last_states)

    def test_missing_max_points_returns_none(self):
        class FakeCourseWork:
            def get(self, courseId, id):
                class Resp:
                    def execute(self):
                        return {"id": "cw-1", "title": "No points assignment"}
                return Resp()

        class FakeCourses:
            def courseWork(self):
                return FakeCourseWork()

        class FakeService:
            def courses(self):
                return FakeCourses()

        client = ClassroomClient.__new__(ClassroomClient)
        client.service = FakeService()
        self.assertIsNone(client.get_coursework_max_points("course-1", "cw-1"))

    def test_classroom_get_student_name_retries_after_socket_error(self):
        class FakeProfileRequest:
            def __init__(self):
                self.calls = 0

            def execute(self):
                self.calls += 1
                if self.calls == 1:
                    raise OSError("[Errno 49] Can't assign requested address")
                return {"name": {"fullName": "Ada Lovelace"}}

        class FakeUserProfiles:
            def __init__(self):
                self.request = FakeProfileRequest()

            def get(self, userId):
                return self.request

        class FakeService:
            def __init__(self):
                self.user_profiles = FakeUserProfiles()

            def userProfiles(self):
                return self.user_profiles

        client = ClassroomClient.__new__(ClassroomClient)
        client.service = FakeService()
        self.assertEqual("Ada Lovelace", client.get_student_name("user-1"))

    def test_drive_revision_id_retries_after_socket_error(self):
        class FakeGet:
            def __init__(self):
                self.calls = 0

            def execute(self):
                self.calls += 1
                if self.calls == 1:
                    raise OSError("[Errno 49] Can't assign requested address")
                return {"headRevisionId": "rev-123"}

        class FakeFiles:
            def __init__(self):
                self.get_obj = FakeGet()

            def get(self, fileId, fields):
                return self.get_obj

        class FakeService:
            def __init__(self):
                self.files_obj = FakeFiles()

            def files(self):
                return self.files_obj

        client = DriveClient.__new__(DriveClient)
        client.service = FakeService()
        self.assertEqual("rev-123", client.get_revision_id("file-1"))

    def test_criterion_score_keeps_justification_field(self):
        score = CriterionScore(
            criterion_id="c1",
            criterion_title="Title",
            score=3,
            max_score=4,
            justification="Strong evidence and clear reasoning.",
        )
        self.assertEqual(score.score, 3)
        self.assertEqual(score.max_score, 4)
        self.assertEqual(score.justification, "Strong evidence and clear reasoning.")

    def test_submissions_are_sorted_by_student_first_name(self):
        class FakeClassroom:
            def get_student_name(self, user_id):
                names = {
                    "u-3": "Zoe Adams",
                    "u-1": "Alice Brown",
                    "u-2": "Mason Chen",
                }
                return names[user_id]

        submissions = [
            Submission("s-3", "course", "cw", "u-3", "file-3", "TURNED_IN"),
            Submission("s-1", "course", "cw", "u-1", "file-1", "TURNED_IN"),
            Submission("s-2", "course", "cw", "u-2", "file-2", "TURNED_IN"),
        ]

        ordered = sort_submissions_by_student_first_name(FakeClassroom(), submissions)
        self.assertEqual(["s-1", "s-2", "s-3"], [s.submission_id for s in ordered])

    def test_select_submission_for_calibration_sorts_by_student_first_name(self):
        submissions = [
            Submission("s-3", "course", "cw", "u-3", "file-3", "TURNED_IN"),
            Submission("s-1", "course", "cw", "u-1", "file-1", "TURNED_IN"),
            Submission("s-2", "course", "cw", "u-2", "file-2", "TURNED_IN"),
        ]
        inputs = iter(["1"])

        selected = calibrate.select_submission_for_calibration(
            submissions,
            set(),
            get_student_name=lambda user_id: {"u-1": "Alice Brown", "u-2": "Bob Chen", "u-3": "Carol Diaz"}[user_id],
            input_func=lambda msg: next(inputs),
        )

        if selected is None:
            self.fail("Expected a submission to be selected for calibration")
        self.assertEqual("s-2", selected.submission_id)

    def test_select_submission_for_calibration_asks_for_a_specific_submission(self):
        submissions = [
            Submission("s-1", "course", "cw", "u-1", "file-1", "TURNED_IN"),
            Submission("s-2", "course", "cw", "u-2", "file-2", "TURNED_IN"),
            Submission("s-3", "course", "cw", "u-3", "file-3", "TURNED_IN"),
        ]
        inputs = iter(["0"])

        selected = calibrate.select_submission_for_calibration(
            submissions,
            {"s-2"},
            get_student_name=lambda user_id: {"u-1": "Alice Brown", "u-2": "Bob Chen", "u-3": "Carol Diaz"}[user_id],
            input_func=lambda msg: next(inputs),
        )

        if selected is None:
            self.fail("Expected a submission to be selected for calibration")
        self.assertEqual("s-1", selected.submission_id)

    def test_prompt_to_continue_calibrating_defaults_to_no(self):
        self.assertFalse(calibrate.prompt_to_continue_calibrating(input_func=lambda msg: ""))
        self.assertTrue(calibrate.prompt_to_continue_calibrating(input_func=lambda msg: "yes"))

    def test_prompt_for_grading_instructions_keeps_existing_value(self):
        existing = "Use the rubric and cite evidence."
        result = calibrate.prompt_for_grading_instructions(existing, "Assignment description", input_func=lambda msg: "")
        self.assertEqual(existing, result)

    def test_prompt_for_grading_instructions_replaces_existing_value(self):
        prompts = iter(["replace", "Replacement instructions"])
        result = calibrate.prompt_for_grading_instructions(
            "Existing instructions",
            "Assignment description",
            input_func=lambda msg: next(prompts),
        )
        self.assertEqual("Replacement instructions", result)

    def test_prompt_for_grading_instructions_reprompts_on_invalid_input(self):
        prompts = iter(["garbage", "n"])
        result = calibrate.prompt_for_grading_instructions(
            "Existing instructions",
            "Assignment description",
            input_func=lambda msg: next(prompts),
        )
        self.assertEqual("Assignment description", result)

    def test_should_use_custom_rubric_requires_explicit_opt_in(self):
        self.assertFalse(grader.should_use_custom_rubric("Read the essay and grade it", "Write an essay"))
        self.assertFalse(grader.should_use_custom_rubric("Write a 5-page essay and include 3 quotes; -5 per missing citation.", "Write an essay"))
        self.assertTrue(grader.should_use_custom_rubric("Use the saved instructions for this assignment.", "Write an essay", explicit_opt_in=True))

    def test_build_custom_rubric_from_instructions_uses_instruction_topics(self):
        instructions = (
            "Write a persuasive essay with a clear thesis, at least 3 body paragraphs, and two sources. "
            "Use evidence from the text and explain how each quote supports the argument. "
            "End with a conclusion that restates the claim."
        )
        rubric = grader.build_custom_rubric_from_instructions(instructions, max_points=50)

        self.assertEqual(50, rubric.max_total)
        joined = "\n".join(c.title.lower() + " " + c.description.lower() for c in rubric.criteria)
        self.assertIn("thesis", joined)
        self.assertIn("evidence", joined)
        self.assertIn("source", joined)
        self.assertNotIn("discussion questions", joined)
        self.assertNotIn("required entries", joined)

    def test_build_custom_rubric_from_instructions_preserves_total_for_1_to_4_topics(self):
        scenarios = [
            ("Grade based on the quality of quotes used.", 1, 100),
            ("Grade based on the quality of quotes and evidence used to support your claim.", 2, 100),
            ("Use a thesis, include evidence, and organize your paragraphs clearly.", 3, 100),
            ("Write a persuasive essay with a thesis, evidence, clear organization, and analysis of your reasoning.", 4, 100),
        ]
        for instructions, expected_count, max_points in scenarios:
            rubric = grader.build_custom_rubric_from_instructions(instructions, max_points=max_points)
            self.assertEqual(expected_count, len(rubric.criteria))
            self.assertEqual(max_points, rubric.max_total)

    def test_run_once_no_rubric_with_saved_instructions_prompts_once_and_persists_replacement(self):
        class FakeClassroom:
            def get_rubric(self, course_id, coursework_id):
                return None

            def get_coursework_max_points(self, course_id, coursework_id):
                return 100

            def list_turned_in_submissions(self, course_id, coursework_id):
                return []

        with tempfile.TemporaryDirectory() as tmpdir:
            original_dir = calibration_store.config.CALIBRATION_DIR
            calibration_store.config.CALIBRATION_DIR = tmpdir
            original_load_file = calibration_store.load_file
            original_save_file = calibration_store.save_file
            original_calibrated = calibration_store.calibrated_submission_ids
            original_already_graded = report_writer.already_graded_submission_ids
            try:
                calibration_store.load_file = lambda coursework_id: {"grading_instructions": "Saved instructions", "examples": []}
                captured = {}

                def fake_save_file(coursework_id, payload):
                    captured["payload"] = payload

                calibration_store.save_file = fake_save_file
                calibration_store.calibrated_submission_ids = lambda coursework_id: set()
                report_writer.already_graded_submission_ids = lambda *args, **kwargs: set()
                with mock.patch("builtins.input", side_effect=["replace", "Replacement instructions"]):
                    with mock.patch.object(sys, "stdin", mock.Mock(isatty=lambda: True)):
                        result = pipeline.run_once(
                            cast(ClassroomClient, FakeClassroom()),
                            cast(DriveClient, DriveClient.__new__(DriveClient)),
                            "course-1",
                            {"id": "cw-1", "title": "Essay 1", "description": "Assignment description"},
                        )
                        self.assertEqual(0, result)
                        self.assertEqual("Replacement instructions", captured["payload"]["grading_instructions"])
            finally:
                calibration_store.config.CALIBRATION_DIR = original_dir
                calibration_store.load_file = original_load_file
                calibration_store.save_file = original_save_file
                calibration_store.calibrated_submission_ids = original_calibrated
                report_writer.already_graded_submission_ids = original_already_graded

    def test_run_once_no_rubric_skips_custom_input_when_not_interactive(self):
        class FakeClassroom:
            def get_rubric(self, course_id, coursework_id):
                return None

            def get_coursework_max_points(self, course_id, coursework_id):
                return 100

            def list_turned_in_submissions(self, course_id, coursework_id):
                return []

        with tempfile.TemporaryDirectory() as tmpdir:
            original_dir = calibration_store.config.CALIBRATION_DIR
            original_load_file = calibration_store.load_file
            original_save_file = calibration_store.save_file
            original_calibrated = calibration_store.calibrated_submission_ids
            original_already_graded = report_writer.already_graded_submission_ids
            try:
                calibration_store.config.CALIBRATION_DIR = tmpdir
                calibration_store.load_file = lambda coursework_id: {"grading_instructions": "", "examples": []}
                calibration_store.save_file = lambda *args, **kwargs: None
                calibration_store.calibrated_submission_ids = lambda coursework_id: set()
                report_writer.already_graded_submission_ids = lambda *args, **kwargs: set()
                with mock.patch("builtins.input", side_effect=AssertionError("input should not be called")):
                    with mock.patch.object(sys, "stdin", mock.Mock(isatty=lambda: False)):
                        result = pipeline.run_once(
                            cast(ClassroomClient, FakeClassroom()),
                            cast(DriveClient, DriveClient.__new__(DriveClient)),
                            "course-1",
                            {"id": "cw-1", "title": "Essay 1", "description": "Assignment description"},
                        )
                        self.assertEqual(0, result)
            finally:
                calibration_store.config.CALIBRATION_DIR = original_dir
                calibration_store.load_file = original_load_file
                calibration_store.save_file = original_save_file
                calibration_store.calibrated_submission_ids = original_calibrated
                report_writer.already_graded_submission_ids = original_already_graded

    def test_run_once_regrades_unchanged_submission_only_when_confirmed(self):
        classroom = mock.Mock()
        classroom.get_rubric.return_value = make_fallback_rubric(100)
        classroom.get_coursework_max_points.return_value = 100
        classroom.get_student_name.return_value = "Alice Brown"
        classroom.list_turned_in_submissions.return_value = [
            Submission("s-1", "course-1", "cw-1", "u-1", "file-1", "TURNED_IN")
        ]
        drive = mock.Mock()
        drive.get_revision_id.return_value = "rev-1"
        drive.export_text.return_value = "essay"
        grade = mock.Mock(side_effect=lambda *args, **kwargs: GradeResult("", [], 90, 100, "ok"))
        coursework = {"id": "cw-1", "title": "Essay 1", "description": ""}

        with tempfile.TemporaryDirectory() as tmpdir:
            output_path = os.path.join(tmpdir, "out.csv")
            with mock.patch.multiple(
                pipeline.config,
                DB_PATH=os.path.join(tmpdir, "state.sqlite3"),
                OUTPUT_PATH=output_path,
                CALIBRATION_DIR=tmpdir,
            ), mock.patch.object(pipeline, "grade_essay", grade), mock.patch.object(
                sys, "stdin", mock.Mock(isatty=lambda: True)
            ):
                def run():
                    return pipeline.run_once(
                        classroom, drive, "course-1", coursework, regrade_already_graded=False
                    )

                self.assertEqual(1, run())
                with mock.patch("builtins.input", return_value="n"):
                    self.assertEqual(0, run())
                with mock.patch("builtins.input", return_value="y"):
                    self.assertEqual(1, run())

                self.assertEqual(2, grade.call_count)
                with open(output_path, newline="", encoding="utf-8") as f:
                    self.assertEqual(2, len(list(csv.DictReader(f))))

    def test_select_submission_for_calibration_reuses_shared_name_cache_across_calls(self):
        calls = {}

        def fake_get_student_name(user_id):
            calls[user_id] = calls.get(user_id, 0) + 1
            return {"u-1": "Alice Brown", "u-2": "Bob Chen", "u-3": "Carol Diaz"}[user_id]

        submissions = [
            Submission("s-3", "course", "cw", "u-3", "file-3", "TURNED_IN"),
            Submission("s-1", "course", "cw", "u-1", "file-1", "TURNED_IN"),
            Submission("s-2", "course", "cw", "u-2", "file-2", "TURNED_IN"),
        ]
        shared_cache = {}

        first = calibrate.select_submission_for_calibration(
            submissions,
            set(),
            get_student_name=fake_get_student_name,
            input_func=lambda msg: "0",
            name_cache=shared_cache,
        )
        if first is None:
            self.fail("Expected the first calibration selection to succeed")

        second = calibrate.select_submission_for_calibration(
            submissions,
            {first.submission_id},
            get_student_name=fake_get_student_name,
            input_func=lambda msg: "0",
            name_cache=shared_cache,
        )
        if second is None:
            self.fail("Expected the second calibration selection to succeed")

        self.assertEqual("s-1", first.submission_id)
        self.assertEqual("s-2", second.submission_id)
        self.assertEqual({"u-1": 1, "u-2": 1, "u-3": 1}, calls)

    def test_calibration_store_uses_file_level_grading_instructions(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            old_cwd = os.getcwd()
            try:
                os.chdir(tmpdir)
                calibration_store.config.CALIBRATION_DIR = os.path.join(tmpdir, "calibration")
                os.makedirs(calibration_store.config.CALIBRATION_DIR, exist_ok=True)

                calibration_store.save("cw-1", [{"submission_id": "sub-1", "grading_instructions": "legacy rule"}])
                self.assertEqual("legacy rule", calibration_store.load_file("cw-1")["grading_instructions"])
                self.assertEqual([{"submission_id": "sub-1"}], calibration_store.load("cw-1"))

                calibration_store.add_example("cw-1", {"submission_id": "sub-2", "essay_text": "text"})
                saved = calibration_store.load_file("cw-1")
                self.assertEqual("legacy rule", saved["grading_instructions"])
                self.assertEqual(["sub-1", "sub-2"], [ex["submission_id"] for ex in saved["examples"]])
                self.assertNotIn("grading_instructions", saved["examples"][0])
            finally:
                os.chdir(old_cwd)
                calibration_store.config.CALIBRATION_DIR = os.path.join(os.getcwd(), "calibration")

    def test_select_submission_for_calibration_reuses_student_name_cache(self):
        calls = {}

        def fake_get_student_name(user_id):
            calls[user_id] = calls.get(user_id, 0) + 1
            return {"u-1": "Alice Brown", "u-2": "Bob Chen", "u-3": "Carol Diaz"}[user_id]

        submissions = [
            Submission("s-3", "course", "cw", "u-3", "file-3", "TURNED_IN"),
            Submission("s-1", "course", "cw", "u-1", "file-1", "TURNED_IN"),
            Submission("s-2", "course", "cw", "u-2", "file-2", "TURNED_IN"),
        ]

        selected = calibrate.select_submission_for_calibration(
            submissions,
            set(),
            get_student_name=fake_get_student_name,
            input_func=lambda msg: "0",
        )
        if selected is None:
            self.fail("Expected a submission to be selected for calibration")

        self.assertEqual("s-1", selected.submission_id)
        self.assertEqual({"u-1": 1, "u-2": 1, "u-3": 1}, calls)

    def test_already_graded_submission_ids_handles_missing_file_and_blank_ids(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "grades.csv")
            self.assertEqual(set(), report_writer.already_graded_submission_ids("course-1", "Essay 1", output_path=path))

            with open(path, "w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow(["course_id", "coursework_id", "coursework_title", "submission_id"])
                writer.writerow(["course-1", "cw-1", "Essay 1", ""])
                writer.writerow(["course-1", "cw-1", "Essay 1", "   "])
                writer.writerow(["course-1", "cw-1", "Essay 1", "sub-123"])

            self.assertEqual({"sub-123"}, report_writer.already_graded_submission_ids("course-1", "Essay 1", coursework_id="cw-1", output_path=path))

    def test_already_graded_submission_ids_matches_coursework_id_and_title_fallback(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "grades.csv")
            with open(path, "w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow(["course_id", "coursework_id", "coursework_title", "submission_id"])
                writer.writerow(["course-1", "cw-1", "Essay 1", "sub-1"])
                writer.writerow(["course-1", "cw-2", "Essay 1", "sub-2"])
                writer.writerow(["course-1", "cw-1", "Essay 1", "sub-3"])

            self.assertEqual({"sub-1", "sub-3"}, report_writer.already_graded_submission_ids("course-1", "Essay 1", coursework_id="cw-1", output_path=path))

            legacy_path = os.path.join(tmpdir, "legacy_grades.csv")
            with open(legacy_path, "w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow(["course_id", "coursework_title", "submission_id"])
                writer.writerow(["course-1", "Essay 1", "legacy-1"])
                writer.writerow(["course-1", "Essay 1", "legacy-2"])
                writer.writerow(["course-1", "Essay 2", "legacy-3"])

            self.assertEqual({"legacy-1", "legacy-2"}, report_writer.already_graded_submission_ids("course-1", "Essay 1", output_path=legacy_path))


if __name__ == "__main__":
    unittest.main()
