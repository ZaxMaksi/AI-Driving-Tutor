# AI Driving Tutor

Освітня веб-платформа для вивчення Правил дорожнього руху України (Постанова КМУ № 1306) та підготовки до теоретичного іспиту на отримання посвідчення водія з інтелектуальним ШІ-автоінструктором на базі **RAG (PostgreSQL + pgvector) та Google Gemini API**.

---

## Поточний статус проекту

- **Нормативний корпус та RAG:** 34 розділи ПДР (297 пунктів + знаки та розмітка розділів 33–34) нарізано на **433 смислові фрагменти (`RuleChunk`)** і проіндексовано векторними представленнями `gemini-embedding-001` у PostgreSQL + `pgvector`.
- **Банк питань:** 142 записи в `official_questions.json` (141 активне питання; 137 із підтвердженою прив'язкою до норм ПДР, 5 позначено як `needs_review`).
- **Тестове покриття:** **58 тестів backend** (`57` пройдено в офлайн-режимі, `1` живий інтеграційний тест `LiveGeminiIntegrationTests` пройдено окремо з `RUN_GEMINI_INTEGRATION=1`) + **1 unit-тест frontend** (`npm test`).
- **Frontend збірка:** TypeScript (`tsc -b`) + Vite білдяться без помилок.
- **OpenAPI / Swagger:** специфікація проходить `manage.py spectacular --validate` із 0 помилок та 0 попереджень.

---

## Технологічний стек

### Backend
- **Python:** 3.12.10
- **Django:** 5.2.19 (модульний моноліт)
- **Django REST Framework:** 3.18.3
- **PostgreSQL + pgvector:** PostgreSQL 18 (`pgvector/pgvector:pg18`, розширення `vector` 0.8.7) на порту `5433`
- **Автентифікація:** JWT (SimpleJWT 5.5.1 — access / refresh токени)
- **Документація API:** drf-spectacular 0.30.0 (OpenAPI 3.0 / Swagger UI / Redoc)
- **Обробка зображень:** Pillow 13.0.0
- **Керування конфігурацією:** django-environ 0.14.0 (`DEBUG=False` за замовчуванням)

### Frontend
- **React:** 19.3
- **TypeScript / Vite:** 8.3
- **Стилізація:** Tailwind CSS 4.3
- **Іконки:** Lucide React
- **Маршрутизація:** React Router DOM 7
- **HTTP-клієнт:** Axios з автоматичним оновленням JWT-токенів

### ШІ та RAG
- **SDK:** `google-genai` 3.6.1
- **Модель генерації:** `gemini-3.5-flash-lite` (конфігурується через `GEMINI_MODEL`; за відсутності ключа доступний `MockAIProvider`)
- **Embedding-модель:** `gemini-embedding-001` (`768` вимірів, конфігурується через `GEMINI_EMBEDDING_MODEL`)
- **Можливості:**
  - Консультація через гібридний RAG (косинусна близькість `pgvector` + лексичний/кодний пошук по всьому корпусу або у вибраному розділі) із чесною відмовою при недостатньому контексті.
  - Пояснення помилок із пріоритетом явно прив'язаних до питання пунктів ПДР і серверним захистом від підглядання під час активного іспиту.
  - Генератор навчальних питань із 4-рівневою валідацією (структура, існування пункту в БД, числова узгодженість з контекстом, семантична верифікація), миттєвим навчальним фідбеком і обов'язковим статусом модерації `pending`.
  - Реальне журналювання вхідних/вихідних токенів, тривалості та статусів викликів у `AIGenerationLog`.

---

## Архітектура модулів Django (`backend/`)

1. **`users`** — реєстрація, авторизація, кастомна модель `User` (email замість username), профіль.
2. **`traffic_rules`** — база ПДР України, `RuleChunk` з векторними embeddings, чанкінг, гібридний retriever, команди `import_traffic_rules` та `index_traffic_rules`.
3. **`questions`** — банк офіційних та ШІ-згенерованих питань, структуровані посилання на ПДР (`rule_points`, `rule_references`, `link_status`), зображення та ендпоінти модерації для адміністраторів.
4. **`testing`** — тестові сесії (`exam`, `by_topic`, `mixed`, `ai_training`), фіксація питань сесії, серверна перевірка відповідей та приховування правильних варіантів/пояснень під час активного іспиту.
5. **`progress`** — зведена статистика користувача, прогрес за розділами, рекомендації.
6. **`ai_tutor`** — абстракція провайдерів (Gemini/Mock), захист від prompt injection, таймаути, retries, rate limits, квоти, `AIGenerationLog` та команда `evaluate_ai`.

---

## Запуск з чистого середовища

### 1. Підготовка `.env` та залежностей
```powershell
Copy-Item .env.example .env
# Для локальної розробки вкажіть DJANGO_DEBUG=True (або згенеруйте надійний DJANGO_SECRET_KEY)
# За наявності ключа Gemini додайте GEMINI_API_KEY=...; без ключа автоматично працюватиме mock-режим

python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### 2. Запуск бази даних PostgreSQL + pgvector
```powershell
docker compose up -d
```

### 3. Міграції, імпорт ПДР, сідінг питань та індексація RAG
```powershell
python backend/manage.py migrate
python backend/manage.py import_traffic_rules
python backend/manage.py seed_official_questions

# Індексація фрагментів ПДР (використовує Gemini при наявності GEMINI_API_KEY або mock)
python backend/manage.py index_traffic_rules
```
> Примітка щодо оновлення корпусу ПДР: після зміни `traffic_rules.md` повторно виконайте `import_traffic_rules` і `index_traffic_rules` — змінені фрагменти переіндексуються автоматично без дублікатів. Для примусової переіндексації при зміні моделі використовуйте `--force`.

### 4. Запуск тестів та оцінювання якості (Evaluation)
```powershell
# Backend unit, API, security та RAG тести (офлайн, без викликів Gemini):
python backend/manage.py test

# Живі інтеграційні тести з реальним Gemini API (потрібен GEMINI_API_KEY):
$env:RUN_GEMINI_INTEGRATION="1"; python backend/manage.py test ai_tutor.test_integration_live

# Оцінювання retrieval / mock / gemini якості:
python backend/manage.py evaluate_ai --mode retrieval_only
python backend/manage.py evaluate_ai --mode mock
python backend/manage.py evaluate_ai --mode gemini --delay 2.5

# Frontend тести, лінт та збірка:
cd frontend
npm install
npm test
npm run lint
npm run build
```

### 5. Запуск серверів розробки
```powershell
# Backend:
python backend/manage.py runserver 8000

# Frontend (в іншому терміналі):
cd frontend
npm run dev
```
Клієнтський інтерфейс доступний за адресою `http://localhost:5173/`.

---

## Документація проекту

- [docs/PROJECT_PASSPORT.md](docs/PROJECT_PASSPORT.md) — паспорт проекту, функції, обмеження та структура.
- [docs/ADR.md](docs/ADR.md) — архітектурні рішення (включно з RAG, pgvector, чанкінгом та безпекою).
- [AI_USAGE.md](AI_USAGE.md) — AI-провайдери, моделі, mock-режим, ліміти, помилки та результати оцінювання.
- [docs/architecture.md](docs/architecture.md) — ER-діаграма БД, RAG-потік та принципи безпеки.
- [docs/api.md](docs/api.md) — довідник REST API ендпоінтів.
- Інтерактивна специфікація API: `http://localhost:8000/api/docs/` (Swagger UI), `http://localhost:8000/api/redoc/` (Redoc), `http://localhost:8000/api/schema/` (OpenAPI).
