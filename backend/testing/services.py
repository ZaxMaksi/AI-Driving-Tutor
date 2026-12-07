from collections import defaultdict
import random
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from questions.models import Question
from testing.models import SessionQuestion, TestSession, UserAnswer


class TestSessionService:
    """Сервісний шар управління життєвим циклом тестових сесій."""

    @staticmethod
    def _select_exam_questions(queryset, target_count=20):
        """
        Формування збалансованого випадкового білета офіційного іспиту з охопленням усіх розділів ПДР:
        1. Охоплення максимальної кількості різних розділів ПДР (стратифікація).
        2. Баланс текстових та візуальних ситуаційних питань (з зображеннями).
        3. Повна рандомізація набору та порядку питань у кожній сесії.
        """
        all_questions = list(queryset.select_related("section").prefetch_related("images"))
        if len(all_questions) <= target_count:
            random.shuffle(all_questions)
            return all_questions

        section_map = defaultdict(list)
        for q in all_questions:
            sec_id = q.section_id or 0
            section_map[sec_id].append(q)

        for sec_id in section_map:
            random.shuffle(section_map[sec_id])

        selected = []
        selected_ids = set()

        # 1. Забезпечуємо візуальні ситуаційні питання з дорожньою обстановкою
        visual_pool = [q for q in all_questions if q.images.exists()]
        random.shuffle(visual_pool)
        target_visual = min(len(visual_pool), max(4, target_count // 3))

        for vq in visual_pool:
            if len(selected) >= target_visual:
                break
            if vq.id not in selected_ids:
                selected.append(vq)
                selected_ids.add(vq.id)

        # 2. Рівномірне охоплення різних розділів ПДР (по 1 питанню з перемішаних розділів)
        sections = list(section_map.keys())
        random.shuffle(sections)

        for sec_id in sections:
            if len(selected) >= target_count:
                break
            sec_qs = [q for q in section_map[sec_id] if q.id not in selected_ids]
            if sec_qs:
                pick = sec_qs[0]
                selected.append(pick)
                selected_ids.add(pick.id)

        # 3. Якщо залишилися вільні слоти, добираємо випадкові питання з решти бази
        if len(selected) < target_count:
            remaining = [q for q in all_questions if q.id not in selected_ids]
            random.shuffle(remaining)
            needed = target_count - len(selected)
            selected.extend(remaining[:needed])

        random.shuffle(selected)
        return selected[:target_count]

    @staticmethod
    def start_session(user, mode=TestSession.Mode.EXAM, section=None, question_count=20):
        """Створення нової тестової сесії та формування випадкового набору питань."""
        queryset = Question.objects.filter(
            is_active=True,
            ai_status=Question.AIStatus.APPROVED,
        )

        if mode == TestSession.Mode.BY_TOPIC:
            if not section:
                raise ValidationError({"section": "Для тесту за розділом необхідно вказати розділ ПДР."})
            queryset = queryset.filter(section=section)
        elif mode == TestSession.Mode.AI_TRAINING:
            ai_qs = queryset.filter(question_type=Question.QuestionType.AI_GENERATED)
            if ai_qs.exists():
                queryset = ai_qs

        available_count = queryset.count()
        if available_count == 0:
            raise ValidationError("Не знайдено доступних питань для вибраних критеріїв тесту.")

        actual_count = min(question_count, available_count)

        with transaction.atomic():
            session = TestSession.objects.create(
                user=user,
                mode=mode,
                section=section,
                total_questions=actual_count,
                status=TestSession.Status.IN_PROGRESS,
            )

            # Формуємо випадковий набір питань залежно від режиму
            if mode == TestSession.Mode.EXAM:
                selected_questions = TestSessionService._select_exam_questions(queryset, actual_count)
            else:
                qs_list = list(queryset.select_related("section").prefetch_related("images"))
                random.shuffle(qs_list)
                selected_questions = qs_list[:actual_count]

            session_questions = [
                SessionQuestion(session=session, question=q, order=idx)
                for idx, q in enumerate(selected_questions)
            ]
            SessionQuestion.objects.bulk_create(session_questions)

        return session

    @staticmethod
    def submit_answer(session, question_id, selected_option_id, time_spent=0):
        """Прийом та бекенд-перевірка відповіді користувача на питання."""
        if session.status != TestSession.Status.IN_PROGRESS:
            raise ValidationError("Тестова сесія вже завершена або перервана.")

        question = Question.objects.filter(id=question_id, is_active=True).first()
        if not question:
            raise ValidationError({"question_id": "Питання не знайдено."})

        # Перевірка належності питання до сформованого білета сесії
        if session.session_questions.exists() and not session.session_questions.filter(question=question).exists():
            raise ValidationError({"question_id": "Це питання не належить до поточної тестової сесії."})

        # Офіційне правило ПДР: відповідь на питання надається лише один раз без можливості виправлення
        if session.user_answers.filter(question=question).exists():
            raise ValidationError("Відповідь на це питання вже надана і не може бути змінена.")

        # Перевірка: чи належить варіант відповіді цьому питанню
        selected_option = question.answers.filter(id=selected_option_id).first()
        if not selected_option:
            raise ValidationError({"selected_option_id": "Вказаний варіант відповіді не належить даному питанню."})

        # Критичний архітектурний принцип: правильність перевіряється виключно бекендом
        is_correct = selected_option.is_correct

        with transaction.atomic():
            answer = UserAnswer.objects.create(
                session=session,
                question=question,
                selected_option=selected_option,
                is_correct=is_correct,
                time_spent_seconds=time_spent,
            )

            # Оновлюємо лічильники сесії
            correct_count = session.user_answers.filter(is_correct=True).count()
            incorrect_count = session.user_answers.filter(is_correct=False).count()

            session.correct_answers_count = correct_count
            session.incorrect_answers_count = incorrect_count
            session.save(update_fields=["correct_answers_count", "incorrect_answers_count"])

            # Якщо в режимі офіційного іспиту допущено 3 помилки — МИТТЄВЕ дострокове завершення (іспит не складено)
            if session.mode == TestSession.Mode.EXAM and incorrect_count >= 3:
                TestSessionService.finish_session(session)
            elif session.user_answers.count() >= session.total_questions:
                # Всі питання пройдені — завершуємо сесію
                TestSessionService.finish_session(session)

        return answer

    @staticmethod
    def finish_session(session):
        """Завершення тестової сесії та підбиття остаточних результатів."""
        if session.status == TestSession.Status.COMPLETED:
            return session

        with transaction.atomic():
            now = timezone.now()
            session.completed_at = now
            session.status = TestSession.Status.COMPLETED

            if session.started_at:
                session.duration_seconds = int((now - session.started_at).total_seconds())

            # Критерій складання офіційного іспиту ПДР України: не більше 2 помилок
            if session.mode == TestSession.Mode.EXAM:
                session.is_passed = session.incorrect_answers_count <= 2 and session.user_answers.count() >= session.total_questions
            else:
                total_answered = session.user_answers.count()
                success_ratio = (session.correct_answers_count / total_answered) if total_answered > 0 else 0
                session.is_passed = success_ratio >= 0.85

            session.save()

            # Оновлення прогресу та статистики користувача
            from progress.models import UserStatistics, TopicProgress
            stats, _ = UserStatistics.objects.get_or_create(user=session.user)
            stats.total_questions_answered += session.user_answers.count()
            stats.total_correct_answers += session.correct_answers_count

            if session.is_passed:
                if session.mode == TestSession.Mode.EXAM:
                    stats.total_exams_passed += 1
                else:
                    stats.total_tests_passed += 1

            if stats.total_questions_answered > 0:
                stats.success_rate_percent = round(
                    (stats.total_correct_answers / stats.total_questions_answered) * 100, 2
                )
            stats.save()

            # Якщо тест був тематичним, оновлюємо TopicProgress
            if session.section:
                topic, _ = TopicProgress.objects.get_or_create(
                    user=session.user, section=session.section
                )
                topic.questions_attempted += session.user_answers.count()
                topic.correct_answers += session.correct_answers_count
                topic.incorrect_answers += session.incorrect_answers_count
                if topic.questions_attempted > 0:
                    topic.is_mastered = (topic.correct_answers / topic.questions_attempted) >= 0.90
                topic.save()

        return session
