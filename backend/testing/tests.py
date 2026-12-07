from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from progress.models import TopicProgress, UserStatistics
from questions.models import AnswerOption, Question
from testing.models import TestSession, UserAnswer
from traffic_rules.models import RuleDocument, RuleSection

User = get_user_model()


class TestingModuleTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="candidate@example.com",
            password="StrongPassword123!",
        )
        self.other_user = User.objects.create_user(
            email="other@example.com",
            password="StrongPassword123!",
        )

        self.doc = RuleDocument.objects.create(
            title="ПДР України", document_number="1306", is_active=True
        )
        self.section = RuleSection.objects.create(
            document=self.doc, number=1, title="Загальні положення"
        )

        # Створюємо 3 тестові питання
        self.questions = []
        for i in range(1, 4):
            q = Question.objects.create(
                text=f"Тестове питання #{i}?",
                section=self.section,
                question_type=Question.QuestionType.OFFICIAL,
                ai_status=Question.AIStatus.APPROVED,
            )
            AnswerOption.objects.create(
                question=q, text="Правильний", is_correct=True, order=1
            )
            AnswerOption.objects.create(
                question=q, text="Помилковий", is_correct=False, order=2
            )
            self.questions.append(q)

        self.start_url = reverse("testing:session-start")
        self.sessions_url = reverse("testing:session-list")

    def test_start_test_session_creates_session(self):
        self.client.force_authenticate(user=self.user)
        payload = {
            "mode": TestSession.Mode.BY_TOPIC,
            "section_id": self.section.id,
            "question_count": 2,
        }
        response = self.client.post(self.start_url, payload)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["total_questions"], 2)
        self.assertEqual(response.data["status"], "in_progress")

    def test_submit_answer_and_backend_verification(self):
        self.client.force_authenticate(user=self.user)
        session = TestSession.objects.create(
            user=self.user,
            mode=TestSession.Mode.BY_TOPIC,
            section=self.section,
            total_questions=2,
        )

        q1 = self.questions[0]
        correct_opt = q1.answers.get(is_correct=True)
        q2 = self.questions[1]
        incorrect_opt = q2.answers.get(is_correct=False)

        # Відповідаємо правильно на перше
        answer_url = reverse(
            "testing:submit-answer", kwargs={"pk": session.id}
        )
        resp1 = self.client.post(
            answer_url,
            {
                "question_id": q1.id,
                "selected_option_id": correct_opt.id,
                "time_spent_seconds": 15,
            },
        )
        self.assertEqual(resp1.status_code, status.HTTP_200_OK)
        self.assertTrue(resp1.data["is_correct"])

        # Відповідаємо неправильно на друге
        resp2 = self.client.post(
            answer_url,
            {
                "question_id": q2.id,
                "selected_option_id": incorrect_opt.id,
                "time_spent_seconds": 20,
            },
        )
        self.assertEqual(resp2.status_code, status.HTTP_200_OK)
        self.assertFalse(resp2.data["is_correct"])

        session.refresh_from_db()
        self.assertEqual(session.correct_answers_count, 1)
        self.assertEqual(session.incorrect_answers_count, 1)

    def test_finish_test_session_updates_progress_and_statistics(self):
        self.client.force_authenticate(user=self.user)
        session = TestSession.objects.create(
            user=self.user,
            mode=TestSession.Mode.BY_TOPIC,
            section=self.section,
            total_questions=2,
        )

        # Даємо 2 правильні відповіді
        for q in self.questions[:2]:
            correct_opt = q.answers.get(is_correct=True)
            UserAnswer.objects.create(
                session=session,
                question=q,
                selected_option=correct_opt,
                is_correct=True,
            )
        session.correct_answers_count = 2
        session.save()

        finish_url = reverse(
            "testing:finish-session", kwargs={"pk": session.id}
        )
        response = self.client.post(finish_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["status"], "completed")
        self.assertTrue(response.data["is_passed"])

        # Перевіряємо агреговану статистику
        stats = UserStatistics.objects.get(user=self.user)
        self.assertEqual(stats.total_questions_answered, 2)
        self.assertEqual(stats.total_correct_answers, 2)
        self.assertEqual(stats.success_rate_percent, 100.0)

        # Перевіряємо прогрес за темою
        topic = TopicProgress.objects.get(user=self.user, section=self.section)
        self.assertEqual(topic.correct_answers, 2)
        self.assertTrue(topic.is_mastered)

    def test_cannot_access_other_user_session(self):
        other_session = TestSession.objects.create(
            user=self.other_user,
            mode=TestSession.Mode.EXAM,
            total_questions=20,
        )
        self.client.force_authenticate(user=self.user)
        detail_url = reverse(
            "testing:session-detail", kwargs={"pk": other_session.id}
        )
        response = self.client.get(detail_url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_cannot_answer_completed_session(self):
        self.client.force_authenticate(user=self.user)
        session = TestSession.objects.create(
            user=self.user,
            mode=TestSession.Mode.BY_TOPIC,
            section=self.section,
            total_questions=2,
            status=TestSession.Status.COMPLETED,
        )
        q = self.questions[0]
        opt = q.answers.first()

        answer_url = reverse("testing:submit-answer", kwargs={"pk": session.id})
        response = self.client.post(
            answer_url,
            {"question_id": q.id, "selected_option_id": opt.id},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("вже завершена", str(response.data))

    def test_cannot_submit_option_from_another_question(self):
        self.client.force_authenticate(user=self.user)
        session = TestSession.objects.create(
            user=self.user,
            mode=TestSession.Mode.BY_TOPIC,
            section=self.section,
            total_questions=2,
        )
        q1 = self.questions[0]
        q2 = self.questions[1]
        wrong_question_opt = q2.answers.first()

        answer_url = reverse("testing:submit-answer", kwargs={"pk": session.id})
        response = self.client.post(
            answer_url,
            {"question_id": q1.id, "selected_option_id": wrong_question_opt.id},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("не належить даному питанню", str(response.data))

    def test_exam_pass_boundary_conditions(self):
        # Створюємо 20 окремих питань
        exam_questions = []
        for i in range(1, 21):
            q = Question.objects.create(
                text=f"Екзаменаційне питання #{i}?",
                section=self.section,
                question_type=Question.QuestionType.OFFICIAL,
                ai_status=Question.AIStatus.APPROVED,
            )
            opt_c = AnswerOption.objects.create(question=q, text="Правильний", is_correct=True, order=1)
            opt_w = AnswerOption.objects.create(question=q, text="Помилковий", is_correct=False, order=2)
            exam_questions.append((q, opt_c, opt_w))

        # Іспит з 2 помилками -> складено
        session_pass = TestSession.objects.create(
            user=self.user,
            mode=TestSession.Mode.EXAM,
            total_questions=20,
            correct_answers_count=18,
            incorrect_answers_count=2,
        )
        for i, (q, opt_c, opt_w) in enumerate(exam_questions):
            UserAnswer.objects.create(
                session=session_pass,
                question=q,
                selected_option=opt_w if i < 2 else opt_c,
                is_correct=(i >= 2),
            )
        from testing.services import TestSessionService
        TestSessionService.finish_session(session_pass)
        self.assertTrue(session_pass.is_passed)

        # Іспит з 3 помилками -> не складено
        session_fail = TestSession.objects.create(
            user=self.user,
            mode=TestSession.Mode.EXAM,
            total_questions=20,
            correct_answers_count=17,
            incorrect_answers_count=3,
        )
        for i, (q, opt_c, opt_w) in enumerate(exam_questions):
            UserAnswer.objects.create(
                session=session_fail,
                question=q,
                selected_option=opt_w if i < 3 else opt_c,
                is_correct=(i >= 3),
            )
        TestSessionService.finish_session(session_fail)
        self.assertFalse(session_fail.is_passed)

    def test_exam_sessions_have_diverse_randomized_questions_and_session_questions(self):
        # Create additional sections and questions
        for sec_num in [2, 8, 10, 16, 33, 34]:
            sec = RuleSection.objects.create(document=self.doc, number=sec_num, title=f"Розділ {sec_num}")
            for j in range(1, 4):
                q = Question.objects.create(
                    text=f"Питання розділу {sec_num} #{j}",
                    section=sec,
                    question_type=Question.QuestionType.OFFICIAL,
                    ai_status=Question.AIStatus.APPROVED,
                )
                AnswerOption.objects.create(question=q, text="Опція 1", is_correct=True, order=1)
                AnswerOption.objects.create(question=q, text="Опція 2", is_correct=False, order=2)

        self.client.force_authenticate(user=self.user)
        resp1 = self.client.post(self.start_url, {"mode": TestSession.Mode.EXAM, "question_count": 10})
        self.assertEqual(resp1.status_code, status.HTTP_201_CREATED)
        q_ids_1 = [q["id"] for q in resp1.data["questions"]]
        self.assertEqual(len(q_ids_1), 10)

        resp2 = self.client.post(self.start_url, {"mode": TestSession.Mode.EXAM, "question_count": 10})
        self.assertEqual(resp2.status_code, status.HTTP_201_CREATED)
        q_ids_2 = [q["id"] for q in resp2.data["questions"]]
        self.assertEqual(len(q_ids_2), 10)

        # Session questions are saved in DB
        s1 = TestSession.objects.get(id=resp1.data["id"])
        self.assertEqual(s1.session_questions.count(), 10)
        # Questions in session cover multiple sections
        sec_ids = set(sq.question.section_id for sq in s1.session_questions.all())
        self.assertGreater(len(sec_ids), 3)

    def test_cannot_change_already_submitted_answer(self):
        self.client.force_authenticate(user=self.user)
        session = TestSession.objects.create(
            user=self.user,
            mode=TestSession.Mode.EXAM,
            total_questions=20,
        )
        q = self.questions[0]
        opt_c = q.answers.get(is_correct=True)
        opt_w = q.answers.get(is_correct=False)
        answer_url = reverse("testing:submit-answer", kwargs={"pk": session.id})

        # Перша відповідь приймається
        resp1 = self.client.post(answer_url, {"question_id": q.id, "selected_option_id": opt_w.id})
        self.assertEqual(resp1.status_code, status.HTTP_200_OK)

        # Спроба змінити відповідь на інший варіант викликає помилку
        resp2 = self.client.post(answer_url, {"question_id": q.id, "selected_option_id": opt_c.id})
        self.assertEqual(resp2.status_code, status.HTTP_400_BAD_REQUEST)

    def test_exam_terminates_early_on_third_mistake(self):
        self.client.force_authenticate(user=self.user)
        session = TestSession.objects.create(
            user=self.user,
            mode=TestSession.Mode.EXAM,
            total_questions=20,
        )
        answer_url = reverse("testing:submit-answer", kwargs={"pk": session.id})

        # Робимо 3 помилки на трьох різних питаннях
        for i in range(3):
            q = self.questions[i]
            opt_w = q.answers.get(is_correct=False)
            resp = self.client.post(answer_url, {"question_id": q.id, "selected_option_id": opt_w.id})
            self.assertEqual(resp.status_code, status.HTTP_200_OK)

        session.refresh_from_db()
        self.assertEqual(session.incorrect_answers_count, 3)
        self.assertEqual(session.status, TestSession.Status.COMPLETED)
        self.assertFalse(session.is_passed)

    def test_exam_in_progress_hides_explanation_and_correct_option_flags(self):
        from testing.models import SessionQuestion

        self.client.force_authenticate(user=self.user)
        q1 = self.questions[0]
        q1.explanation = "Секретне нормативне пояснення, приховане під час іспиту."
        q1.save()

        exam = TestSession.objects.create(
            user=self.user,
            mode=TestSession.Mode.EXAM,
            total_questions=2,
            status=TestSession.Status.IN_PROGRESS,
        )
        SessionQuestion.objects.create(session=exam, question=q1, order=0)
        SessionQuestion.objects.create(session=exam, question=self.questions[1], order=1)

        wrong_opt = q1.answers.get(is_correct=False)
        ans_resp = self.client.post(
            reverse("testing:submit-answer", kwargs={"pk": exam.id}),
            {"question_id": q1.id, "selected_option_id": wrong_opt.id},
        )
        self.assertEqual(ans_resp.status_code, status.HTTP_200_OK)
        self.assertNotIn("explanation", ans_resp.data["question"])
        for opt in ans_resp.data["question"]["answers"]:
            self.assertNotIn("is_correct", opt)

        # Питання поза сформованим білетом сесії відхиляється
        outside_q = self.questions[2]
        outside_opt = outside_q.answers.first()
        outside_resp = self.client.post(
            reverse("testing:submit-answer", kwargs={"pk": exam.id}),
            {"question_id": outside_q.id, "selected_option_id": outside_opt.id},
        )
        self.assertEqual(outside_resp.status_code, status.HTTP_400_BAD_REQUEST)

        # Після завершення сесії розбір і правильні відповіді стають доступними
        finish_resp = self.client.post(reverse("testing:finish-session", kwargs={"pk": exam.id}))
        self.assertEqual(finish_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(
            finish_resp.data["user_answers"][0]["question"]["explanation"],
            q1.explanation,
        )
        self.assertTrue(
            any("is_correct" in opt for opt in finish_resp.data["user_answers"][0]["question"]["answers"])
        )
