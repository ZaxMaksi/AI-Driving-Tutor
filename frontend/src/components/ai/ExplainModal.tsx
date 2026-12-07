import React, { useEffect, useState } from 'react';
import { Sparkles, X, BookOpen, AlertCircle, ShieldAlert } from 'lucide-react';
import { aiTutorApi } from '../../api/aiTutor';
import { LoadingSpinner } from '../common/LoadingSpinner';
import { formatApiError } from '../../utils/apiError';

interface ExplainModalProps {
  isOpen: boolean;
  onClose: () => void;
  questionId: number;
  selectedOptionId: number;
  sessionId?: number;
  questionText: string;
}

export const ExplainModal: React.FC<ExplainModalProps> = ({
  isOpen,
  onClose,
  questionId,
  selectedOptionId,
  sessionId,
  questionText,
}) => {
  const [loading, setLoading] = useState<boolean>(true);
  const [explanation, setExplanation] = useState<string>('');
  const [citations, setCitations] = useState<string[]>([]);
  const [isMock, setIsMock] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (isOpen && questionId && selectedOptionId) {
      setLoading(true);
      setError(null);
      setCitations([]);
      setIsMock(false);
      aiTutorApi
        .explainMistake({
          question_id: questionId,
          selected_option_id: selectedOptionId,
          session_id: sessionId,
        })
        .then((res) => {
          setExplanation(res.explanation);
          setCitations(res.citations || []);
          setIsMock(Boolean(res.is_mock));
        })
        .catch((err) => {
          setError(
            formatApiError(
              err,
              'Не вдалося отримати пояснення від ШІ. Спробуйте пізніше.'
            )
          );
        })
        .finally(() => {
          setLoading(false);
        });
    }
  }, [isOpen, questionId, selectedOptionId, sessionId]);

  if (!isOpen) return null;

  return (
    <div className="fixed inset-0 z-50 overflow-y-auto bg-slate-900/60 backdrop-blur-xs flex items-center justify-center p-4">
      <div className="bg-white w-full max-w-2xl rounded-2xl shadow-2xl border border-slate-200 overflow-hidden animate-in fade-in zoom-in-95 duration-200">
        {/* Header */}
        <div className="px-6 py-4 bg-gradient-to-r from-blue-600 to-indigo-600 text-white flex items-center justify-between">
          <div className="flex items-center gap-2">
            <div className="p-1.5 rounded-lg bg-white/20">
              <Sparkles className="w-5 h-5 text-amber-300" />
            </div>
            <div>
              <h3 className="font-bold text-base">Розбір помилки від AI-інструктора</h3>
              <p className="text-xs text-blue-100">Персональне пояснення з прив'язкою до норм ПДР</p>
            </div>
          </div>
          <button
            onClick={onClose}
            className="p-1 rounded-lg text-white/80 hover:text-white hover:bg-white/10 transition cursor-pointer"
            aria-label="Закрити"
          >
            <X className="w-5 h-5" />
          </button>
        </div>

        {/* Content */}
        <div className="p-6 max-h-[70vh] overflow-y-auto">
          <div className="mb-4 p-3.5 bg-slate-50 border border-slate-200 rounded-xl">
            <span className="text-xs font-semibold text-slate-500 uppercase tracking-wider block mb-1">
              Питання, в якому допущено помилку:
            </span>
            <p className="text-sm font-medium text-slate-800">{questionText}</p>
          </div>

          {loading ? (
            <div className="py-12">
              <LoadingSpinner
                size="lg"
                text="ШІ аналізує пов'язані пункти ПДР та формує пояснення..."
              />
            </div>
          ) : error ? (
            <div className="p-4 bg-rose-50 border border-rose-200 text-rose-700 rounded-xl flex items-start gap-3">
              <AlertCircle className="w-5 h-5 shrink-0 mt-0.5" />
              <p className="text-sm">{error}</p>
            </div>
          ) : (
            <div className="space-y-4">
              {isMock && (
                <div className="p-2.5 bg-amber-50 border border-amber-200 rounded-xl text-xs text-amber-900 flex items-center gap-2">
                  <ShieldAlert className="w-4 h-4 text-amber-600 shrink-0" />
                  <span>Демонстраційне пояснення у локальному Mock-режимі (без Gemini API).</span>
                </div>
              )}

              <div className="p-4 bg-blue-50/60 border border-blue-100 rounded-xl text-slate-800 text-sm leading-relaxed whitespace-pre-line">
                {explanation}
              </div>

              {citations.length > 0 && (
                <div className="flex flex-wrap items-center gap-1.5">
                  <span className="text-xs font-semibold text-slate-500">Підтверджені пункти:</span>
                  {citations.map((code) => (
                    <span
                      key={code}
                      className="text-xs font-mono font-semibold px-2 py-0.5 rounded bg-blue-100 text-blue-800"
                    >
                      {code}
                    </span>
                  ))}
                </div>
              )}

              <div className="flex items-center gap-2 text-xs text-slate-500">
                <BookOpen className="w-4 h-4 text-blue-600" />
                <span>Відповідь сформована на основі чинних норм ПДР України (Постанова КМУ № 1306)</span>
              </div>
            </div>
          )}
        </div>

        {/* Footer */}
        <div className="px-6 py-3.5 bg-slate-50 border-t border-slate-100 flex justify-end">
          <button
            onClick={onClose}
            className="px-4 py-2 text-sm font-medium text-slate-700 bg-white border border-slate-300 rounded-xl hover:bg-slate-100 transition cursor-pointer"
          >
            Зрозуміло, закрити
          </button>
        </div>
      </div>
    </div>
  );
};
