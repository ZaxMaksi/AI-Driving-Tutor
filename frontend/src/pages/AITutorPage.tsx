import React, { useEffect, useState } from 'react';
import {
  BookOpen,
  Send,
  Sparkles,
  Zap,
  AlertCircle,
  CheckCircle2,
  XCircle,
  ShieldAlert,
} from 'lucide-react';
import { aiTutorApi } from '../api/aiTutor';
import { trafficRulesApi } from '../api/trafficRules';
import {
  AIGenerationLogItem,
  AITutorStatus,
  GeneratedQuestionAnswerResponse,
  GeneratedQuestionResponse,
} from '../types/aiTutor';
import { RuleSection } from '../types/trafficRules';
import { QuestionView } from '../components/testing/QuestionView';
import { LoadingSpinner } from '../components/common/LoadingSpinner';
import { formatApiError } from '../utils/apiError';

interface ChatMessage {
  sender: 'user' | 'tutor';
  text: string;
  time: string;
  citations?: string[];
  sufficientContext?: boolean;
  isMock?: boolean;
  isError?: boolean;
}

export const AITutorPage: React.FC = () => {
  const [activeTab, setActiveTab] = useState<'consult' | 'generator' | 'logs'>('consult');
  const [tutorStatus, setTutorStatus] = useState<AITutorStatus | null>(null);

  // Consultation state
  const [query, setQuery] = useState('');
  const [consultSectionId, setConsultSectionId] = useState<number | null>(null);
  const [consultLoading, setConsultLoading] = useState(false);
  const [chatMessages, setChatMessages] = useState<ChatMessage[]>([
    {
      sender: 'tutor',
      text: 'Вітаю! Я ваш віртуальний автоінструктор ПДР України. Маєте запитання щодо дорожніх ситуацій, знаків, розмітки чи пріоритетів проїзду? Запитайте мене — я знайду точні пункти ПДР у базі та дам обґрунтовану відповідь!',
      time: 'Зараз',
    },
  ]);

  // Question generator state
  const [sections, setSections] = useState<RuleSection[]>([]);
  const [selectedGenSectionId, setSelectedGenSectionId] = useState<number | null>(null);
  const [genLoading, setGenLoading] = useState(false);
  const [genError, setGenError] = useState<string | null>(null);
  const [generatedQuestion, setGeneratedQuestion] = useState<GeneratedQuestionResponse | null>(null);
  const [selectedOptionId, setSelectedOptionId] = useState<number | null>(null);
  const [checkingAnswer, setCheckingAnswer] = useState<boolean>(false);
  const [answerFeedback, setAnswerFeedback] = useState<GeneratedQuestionAnswerResponse | null>(null);
  const [answerError, setAnswerError] = useState<string | null>(null);

  // Logs state
  const [logs, setLogs] = useState<AIGenerationLogItem[]>([]);
  const [logsLoading, setLogsLoading] = useState(false);
  const [logsError, setLogsError] = useState<string | null>(null);

  useEffect(() => {
    trafficRulesApi
      .getSections()
      .then((data) => {
        setSections(data);
        if (data.length > 0) {
          setSelectedGenSectionId(data[0].id);
        }
      })
      .catch((err) => console.error('Error fetching sections:', err));

    aiTutorApi
      .getStatus()
      .then((st) => setTutorStatus(st))
      .catch((err) => console.error('Error fetching AI status:', err));
  }, []);

  const handleSendConsultation = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!query.trim() || consultLoading) return;

    const userText = query.trim();
    setQuery('');
    setChatMessages((prev) => [
      ...prev,
      {
        sender: 'user',
        text: userText,
        time: new Date().toLocaleTimeString('uk-UA', { hour: '2-digit', minute: '2-digit' }),
      },
    ]);

    setConsultLoading(true);
    try {
      const res = await aiTutorApi.consult({
        query: userText,
        section_id: consultSectionId,
      });

      setChatMessages((prev) => [
        ...prev,
        {
          sender: 'tutor',
          text: res.answer,
          time: new Date().toLocaleTimeString('uk-UA', { hour: '2-digit', minute: '2-digit' }),
          citations: res.citations,
          sufficientContext: res.sufficient_context,
          isMock: res.is_mock,
        },
      ]);
    } catch (err) {
      setChatMessages((prev) => [
        ...prev,
        {
          sender: 'tutor',
          text: formatApiError(err, 'Не вдалося отримати відповідь автоінструктора.'),
          time: new Date().toLocaleTimeString('uk-UA', { hour: '2-digit', minute: '2-digit' }),
          isError: true,
        },
      ]);
    } finally {
      setConsultLoading(false);
    }
  };

  const handleGenerateQuestion = async () => {
    if (!selectedGenSectionId) return;
    setGenLoading(true);
    setGenError(null);
    setGeneratedQuestion(null);
    setSelectedOptionId(null);
    setAnswerFeedback(null);
    setAnswerError(null);

    try {
      const question = await aiTutorApi.generateQuestion({ section_id: selectedGenSectionId });
      setGeneratedQuestion(question);
      setTutorStatus((prev) =>
        prev
          ? { ...prev, daily_generations_used: prev.daily_generations_used + 1 }
          : prev
      );
    } catch (err) {
      setGenError(formatApiError(err, 'Не вдалося згенерувати питання.'));
    } finally {
      setGenLoading(false);
    }
  };

  const handleSelectGeneratedOption = async (optId: number) => {
    if (!generatedQuestion || checkingAnswer || answerFeedback) return;
    setSelectedOptionId(optId);
    setCheckingAnswer(true);
    setAnswerError(null);
    try {
      const feedback = await aiTutorApi.answerGeneratedQuestion(generatedQuestion.id, {
        selected_option_id: optId,
      });
      setAnswerFeedback(feedback);
    } catch (err) {
      setAnswerError(formatApiError(err, 'Не вдалося перевірити відповідь на сервері.'));
    } finally {
      setCheckingAnswer(false);
    }
  };

  const handleLoadLogs = () => {
    setActiveTab('logs');
    setLogsLoading(true);
    setLogsError(null);
    aiTutorApi
      .getLogs()
      .then((data) => setLogs(data))
      .catch((err) => setLogsError(formatApiError(err, 'Не вдалося завантажити журнал.')))
      .finally(() => setLogsLoading(false));
  };

  return (
    <div className="max-w-5xl mx-auto py-8 px-4 space-y-6">
      {/* Header Banner */}
      <div className="bg-gradient-to-r from-blue-700 via-indigo-700 to-purple-800 rounded-3xl p-8 text-white shadow-xl flex flex-col md:flex-row items-start md:items-center justify-between gap-6">
        <div className="space-y-2 max-w-xl">
          <div className="flex flex-wrap items-center gap-2">
            <div className="inline-flex items-center gap-1.5 px-3 py-1 rounded-full bg-white/20 text-xs font-bold text-amber-300">
              <Sparkles className="w-4 h-4" />
              <span>{tutorStatus ? tutorStatus.model_name : 'AI Tutor (RAG)'}</span>
            </div>
            {tutorStatus?.is_mock && (
              <span className="inline-flex items-center gap-1 px-3 py-1 rounded-full bg-amber-400/25 border border-amber-300/50 text-xs font-bold text-amber-200">
                <ShieldAlert className="w-3.5 h-3.5" />
                Mock-режим (офлайн демонстрація без API-ключа)
              </span>
            )}
            {tutorStatus && !tutorStatus.is_mock && (
              <span className="inline-flex items-center px-2.5 py-1 rounded-full bg-emerald-400/20 text-xs font-semibold text-emerald-200">
                RAG-індекс: {tutorStatus.indexed_chunks_count} фрагм.
              </span>
            )}
          </div>
          <h1 className="text-2xl md:text-3xl font-extrabold">ШІ-Автоінструктор ПДР</h1>
          <p className="text-xs md:text-sm text-blue-100 leading-relaxed">
            Персональний наставник на базі векторного пошуку (RAG) за офіційними нормами ПДР України
            (Постанова КМУ № 1306).
          </p>
        </div>

        {/* Tab Switcher */}
        <div className="flex bg-white/10 backdrop-blur-md p-1 rounded-2xl border border-white/20 shrink-0">
          <button
            onClick={() => setActiveTab('consult')}
            className={`px-4 py-2 rounded-xl text-xs font-bold transition cursor-pointer ${
              activeTab === 'consult' ? 'bg-white text-blue-700 shadow-md' : 'text-white hover:bg-white/10'
            }`}
          >
            Консультація
          </button>
          <button
            onClick={() => setActiveTab('generator')}
            className={`px-4 py-2 rounded-xl text-xs font-bold transition cursor-pointer ${
              activeTab === 'generator' ? 'bg-white text-blue-700 shadow-md' : 'text-white hover:bg-white/10'
            }`}
          >
            Генератор питань
          </button>
          <button
            onClick={handleLoadLogs}
            className={`px-4 py-2 rounded-xl text-xs font-bold transition cursor-pointer ${
              activeTab === 'logs' ? 'bg-white text-blue-700 shadow-md' : 'text-white hover:bg-white/10'
            }`}
          >
            Аудит запитів
          </button>
        </div>
      </div>

      {/* Mock Mode Warning Banner */}
      {tutorStatus?.is_mock && (
        <div className="p-4 rounded-2xl bg-amber-50 border border-amber-200 text-amber-900 text-xs flex items-start gap-3">
          <ShieldAlert className="w-5 h-5 text-amber-600 shrink-0 mt-0.5" />
          <div>
            <p className="font-bold">Активовано локальний Mock-режим</p>
            <p className="text-amber-800 mt-0.5">
              Ключ Gemini API не налаштовано або увімкнено тестовий режим. Відповіді формуються детерміновано на основі знайдених пунктів ПДР і не є відповідями реальної моделі Gemini.
            </p>
          </div>
        </div>
      )}

      {/* Tab 1: Virtual Instructor Consultation Chat */}
      {activeTab === 'consult' && (
        <div className="bg-white rounded-3xl border border-slate-200 shadow-xs flex flex-col h-[650px] overflow-hidden">
          <div className="px-6 py-3 border-b border-slate-100 bg-slate-50 flex items-center justify-between gap-4 text-xs">
            <span className="font-semibold text-slate-600">Область пошуку RAG:</span>
            <select
              value={consultSectionId || ''}
              onChange={(e) =>
                setConsultSectionId(e.target.value ? parseInt(e.target.value, 10) : null)
              }
              className="py-1 px-3 rounded-lg border border-slate-200 bg-white text-xs text-slate-700 focus:outline-none focus:ring-1 focus:ring-blue-500"
            >
              <option value="">Усі розділи ПДР (векторний пошук по корпусу)</option>
              {sections.map((s) => (
                <option key={s.id} value={s.id}>
                  Розділ {s.number}: {s.title}
                </option>
              ))}
            </select>
          </div>

          {/* Messages list */}
          <div className="flex-1 p-6 overflow-y-auto space-y-4 bg-slate-50/50">
            {chatMessages.map((msg, idx) => (
              <div
                key={idx}
                className={`flex gap-3 max-w-2xl ${
                  msg.sender === 'user' ? 'ml-auto flex-row-reverse' : 'mr-auto'
                }`}
              >
                <div
                  className={`w-8 h-8 rounded-xl flex items-center justify-center shrink-0 text-xs font-bold ${
                    msg.sender === 'user'
                      ? 'bg-blue-600 text-white'
                      : msg.isError
                      ? 'bg-rose-100 text-rose-700 border border-rose-200'
                      : 'bg-purple-100 text-purple-700 border border-purple-200'
                  }`}
                >
                  {msg.sender === 'user' ? 'Ви' : <Sparkles className="w-4 h-4 text-amber-500" />}
                </div>

                <div className="space-y-1.5">
                  <div
                    className={`p-4 rounded-2xl text-sm leading-relaxed whitespace-pre-line shadow-xs ${
                      msg.sender === 'user'
                        ? 'bg-blue-600 text-white rounded-tr-none'
                        : msg.isError
                        ? 'bg-rose-50 border border-rose-200 text-rose-800 rounded-tl-none'
                        : msg.sufficientContext === false
                        ? 'bg-amber-50 border border-amber-200 text-amber-900 rounded-tl-none'
                        : 'bg-white border border-slate-200 text-slate-800 rounded-tl-none'
                    }`}
                  >
                    {msg.text}
                  </div>

                  {msg.citations && msg.citations.length > 0 && (
                    <div className="flex flex-wrap items-center gap-1.5 px-1">
                      <span className="text-[11px] font-semibold text-slate-500 flex items-center gap-1">
                        <BookOpen className="w-3 h-3 text-blue-600" />
                        Використані норми ПДР:
                      </span>
                      {msg.citations.map((code) => (
                        <span
                          key={code}
                          className="text-[11px] font-mono font-semibold px-2 py-0.5 rounded-md bg-blue-50 text-blue-700 border border-blue-200"
                        >
                          {code}
                        </span>
                      ))}
                    </div>
                  )}

                  <span className="text-[10px] text-slate-400 block px-1">
                    {msg.time}
                    {msg.isMock ? ' · Mock-режим' : ''}
                  </span>
                </div>
              </div>
            ))}

            {consultLoading && (
              <div className="flex gap-3 max-w-md">
                <div className="w-8 h-8 rounded-xl bg-purple-100 text-purple-700 border border-purple-200 flex items-center justify-center shrink-0">
                  <Sparkles className="w-4 h-4 text-amber-500 animate-spin" />
                </div>
                <div className="p-4 rounded-2xl bg-white border border-slate-200 text-sm text-slate-500 flex items-center gap-2">
                  <LoadingSpinner size="sm" />
                  <span>Пошук релевантних пунктів ПДР та підготовка відповіді...</span>
                </div>
              </div>
            )}
          </div>

          {/* Chat Input */}
          <form onSubmit={handleSendConsultation} className="p-4 bg-white border-t border-slate-200 flex gap-3">
            <input
              type="text"
              maxLength={1000}
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Напишіть запитання до автоінструктора (напр.: хто має перевагу на круговому русі?)..."
              className="flex-1 px-4 py-3 rounded-xl border border-slate-300 focus:outline-none focus:ring-2 focus:ring-blue-500 text-sm"
            />
            <button
              type="submit"
              disabled={consultLoading || !query.trim()}
              className="px-5 py-3 bg-blue-600 hover:bg-blue-700 text-white font-bold rounded-xl shadow-md transition disabled:opacity-50 cursor-pointer flex items-center gap-1.5 shrink-0 text-sm"
            >
              <span>Запитати</span>
              <Send className="w-4 h-4" />
            </button>
          </form>
        </div>
      )}

      {/* Tab 2: Custom Question Generator */}
      {activeTab === 'generator' && (
        <div className="bg-white rounded-3xl border border-slate-200 p-6 md:p-8 shadow-xs space-y-6">
          <div className="flex flex-wrap items-start justify-between gap-3">
            <div className="space-y-1">
              <h3 className="text-lg font-bold text-slate-900">Генерація навчальних питань</h3>
              <p className="text-xs text-slate-500">
                Питання генерується за обраним розділом ПДР, проходить багаторівневу перевірку фактів
                і зберігається у статусі «pending» до схвалення модератором.
              </p>
            </div>
            {tutorStatus && (
              <span className="text-xs font-semibold px-3 py-1 rounded-full bg-slate-100 text-slate-700">
                Ліміт сьогодні: {tutorStatus.daily_generations_used} / {tutorStatus.daily_generations_limit}
              </span>
            )}
          </div>

          <div className="flex flex-col sm:flex-row gap-4 items-end">
            <div className="flex-1">
              <label className="block text-xs font-bold uppercase tracking-wider text-slate-700 mb-1.5">
                Оберіть розділ ПДР:
              </label>
              <select
                value={selectedGenSectionId || ''}
                onChange={(e) => setSelectedGenSectionId(parseInt(e.target.value, 10))}
                className="w-full p-3 rounded-xl border border-slate-300 text-sm font-medium focus:ring-2 focus:ring-blue-500 focus:outline-none"
              >
                {sections
                  .filter((s) => (s.points_count ?? 1) > 0)
                  .map((s) => (
                    <option key={s.id} value={s.id}>
                      Розділ {s.number}: {s.title}
                    </option>
                  ))}
              </select>
            </div>

            <button
              onClick={handleGenerateQuestion}
              disabled={genLoading || !selectedGenSectionId}
              className="px-6 py-3 bg-gradient-to-r from-purple-600 to-indigo-600 hover:from-purple-700 hover:to-indigo-700 text-white font-bold rounded-xl shadow-md transition flex items-center gap-2 text-sm disabled:opacity-60 cursor-pointer shrink-0"
            >
              {genLoading ? <LoadingSpinner size="sm" /> : <Zap className="w-4 h-4 text-amber-300" />}
              <span>{genLoading ? 'Генерація та перевірка...' : 'Згенерувати питання'}</span>
            </button>
          </div>

          {genError && (
            <div className="p-4 bg-rose-50 border border-rose-200 text-rose-800 rounded-2xl flex items-start gap-3 text-sm">
              <AlertCircle className="w-5 h-5 text-rose-600 shrink-0 mt-0.5" />
              <span>{genError}</span>
            </div>
          )}

          {generatedQuestion && (
            <div className="pt-6 border-t border-slate-100 space-y-5">
              <QuestionView
                question={generatedQuestion}
                selectedOptionId={selectedOptionId}
                onSelectOption={handleSelectGeneratedOption}
                isSubmitting={checkingAnswer}
                isAnswered={!!answerFeedback}
              />

              {answerError && (
                <div className="p-4 bg-rose-50 border border-rose-200 text-rose-800 rounded-2xl text-sm flex items-start gap-2">
                  <AlertCircle className="w-5 h-5 shrink-0" />
                  <span>{answerError}</span>
                </div>
              )}

              {answerFeedback && (
                <div className="space-y-4 animate-in fade-in">
                  <div
                    className={`p-5 rounded-2xl border space-y-3 ${
                      answerFeedback.is_correct
                        ? 'bg-emerald-50 border-emerald-200 text-emerald-950'
                        : 'bg-rose-50 border-rose-200 text-rose-950'
                    }`}
                  >
                    <div className="flex items-center gap-2 font-bold text-base">
                      {answerFeedback.is_correct ? (
                        <>
                          <CheckCircle2 className="w-5 h-5 text-emerald-600" />
                          <span>Правильна відповідь!</span>
                        </>
                      ) : (
                        <>
                          <XCircle className="w-5 h-5 text-rose-600" />
                          <span>Неправильна відповідь</span>
                        </>
                      )}
                    </div>

                    {!answerFeedback.is_correct && answerFeedback.correct_option_text && (
                      <p className="text-sm">
                        <strong className="font-semibold">Правильний варіант:</strong>{' '}
                        {answerFeedback.correct_option_text}
                      </p>
                    )}

                    <div className="p-3.5 bg-white/80 rounded-xl border border-slate-200/80 text-sm text-slate-800 space-y-2">
                      <div className="flex flex-wrap items-center gap-2 text-xs font-bold text-blue-800">
                        <BookOpen className="w-4 h-4" />
                        <span>Пояснення за ПДР України:</span>
                        {answerFeedback.rule_points_numbers.map((pt) => (
                          <span
                            key={pt}
                            className="px-2 py-0.5 rounded bg-blue-100 text-blue-800 font-mono"
                          >
                            Пункт {pt}
                          </span>
                        ))}
                      </div>
                      <p className="leading-relaxed">{answerFeedback.explanation}</p>
                    </div>
                  </div>

                  <div className="p-3.5 bg-blue-50 rounded-xl border border-blue-200 text-xs text-slate-700 flex items-center gap-2">
                    <CheckCircle2 className="w-4 h-4 text-blue-600 shrink-0" />
                    <span>
                      Статус питання в банку: <strong>{answerFeedback.ai_status}</strong> — воно не потрапить
                      до офіційного іспиту без схвалення адміністратором.
                    </span>
                  </div>
                </div>
              )}
            </div>
          )}
        </div>
      )}

      {/* Tab 3: Audit Logs */}
      {activeTab === 'logs' && (
        <div className="bg-white rounded-3xl border border-slate-200 p-6 md:p-8 shadow-xs space-y-4">
          <div className="space-y-1">
            <h3 className="text-lg font-bold text-slate-900">Журнал запитів до ШІ (Аудит)</h3>
            <p className="text-xs text-slate-500">
              Прозорий моніторинг усіх звернень, статусів, витрат токенів та затримок відповіді
            </p>
          </div>

          {logsError && (
            <div className="p-4 bg-rose-50 border border-rose-200 text-rose-800 rounded-xl text-sm">
              {logsError}
            </div>
          )}

          {logsLoading ? (
            <LoadingSpinner size="lg" text="Завантаження журналу..." />
          ) : logs.length === 0 ? (
            <p className="text-sm text-slate-500 py-8 text-center">Записів у журналі поки що немає.</p>
          ) : (
            <div className="space-y-3">
              {logs.map((log) => (
                <div key={log.id} className="p-4 rounded-xl border border-slate-200 bg-slate-50 space-y-2">
                  <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
                    <div className="flex items-center gap-2">
                      <span className="font-bold px-2 py-0.5 rounded bg-blue-100 text-blue-700">
                        {log.request_type_display}
                      </span>
                      <span
                        className={`font-semibold px-2 py-0.5 rounded ${
                          log.is_successful
                            ? 'bg-emerald-100 text-emerald-800'
                            : 'bg-rose-100 text-rose-800'
                        }`}
                      >
                        {log.status_display || (log.is_successful ? 'Успішно' : 'Помилка')}
                      </span>
                      {log.is_mock && (
                        <span className="px-2 py-0.5 rounded bg-amber-100 text-amber-800 font-semibold">
                          Mock
                        </span>
                      )}
                    </div>
                    <span className="text-slate-400">
                      {new Date(log.created_at).toLocaleString('uk-UA')}
                    </span>
                  </div>
                  <div className="text-xs text-slate-500 font-mono flex flex-wrap gap-4">
                    <span>Модель: {log.model_name}</span>
                    {typeof log.prompt_tokens === 'number' && (
                      <span>
                        Токени: {log.prompt_tokens} вх / {log.completion_tokens ?? 0} вих
                      </span>
                    )}
                    {typeof log.duration_ms === 'number' && <span>Час: {log.duration_ms} мс</span>}
                  </div>
                  {log.response_text && (
                    <p className="text-xs text-slate-700 line-clamp-3 bg-white p-3 rounded-lg border border-slate-200">
                      {log.response_text}
                    </p>
                  )}
                </div>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
};
