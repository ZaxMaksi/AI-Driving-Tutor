export interface ApiErrorShape {
  response?: {
    status?: number;
    data?: {
      detail?: string;
      error?: string;
      query?: string[];
      section_id?: string[];
      selected_option_id?: string[];
    };
  };
}

/**
 * Повертає зрозуміле та безпечне повідомлення користувачу без витоку stack trace чи внутрішніх винятків.
 */
export function formatApiError(err: unknown, fallback = 'Сталася помилка під час запиту. Спробуйте ще раз.'): string {
  const apiErr = err as ApiErrorShape | undefined;
  const status = apiErr?.response?.status;
  const data = apiErr?.response?.data;

  const detail =
    data?.detail ||
    data?.error ||
    data?.query?.[0] ||
    data?.section_id?.[0] ||
    data?.selected_option_id?.[0];

  if (status === 429) {
    return detail || 'Перевищено ліміт запитів або добову квоту ШІ. Зачекайте трохи та спробуйте знову.';
  }
  if (status === 504) {
    return detail || 'Час очікування відповіді від сервісу ШІ вичерпано. Спробуйте повторити запит.';
  }
  if (status === 503) {
    return detail || 'Сервіс ШІ або пошуку ПДР тимчасово недоступний. Спробуйте пізніше.';
  }
  if (status === 502) {
    return detail || 'Модель повернула некоректну або порожню відповідь. Спробуйте сформулювати запит інакше.';
  }
  if (status === 422) {
    return detail || 'Відповідь ШІ не пройшла перевірку безпеки або нормативної відповідності ПДР.';
  }
  if (status === 403) {
    return detail || 'Дія заборонена для поточного режиму тестування або облікового запису.';
  }
  if (status === 400) {
    return detail || 'Некоректні дані запиту. Перевірте введену інформацію.';
  }

  return detail || fallback;
}
