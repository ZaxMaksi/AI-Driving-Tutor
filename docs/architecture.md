# Архітектура бази даних та системи AI Driving Tutor

## 1. Загальний огляд

У додатку реалізовано модульну монолітну реляційну та векторну структуру на базі PostgreSQL 18 із розширенням `pgvector`. Система розділена на 6 бізнес-додатків Django:
1. `users` — автентифікація, кастомна модель користувача (`email` замість `username`), JWT-сесії (SimpleJWT).
2. `traffic_rules` — офіційна нормативна база ПДР України (Постанова КМУ № 1306, розділи 1–34, 297 нумерованих пунктів) та таблиця фрагментів `RuleChunk` із 768-вимірними векторними представленнями.
3. `questions` — банк офіційних та ШІ-згенерованих питань, варіанти відповідей, прив'язка до пунктів (`rule_points`) і структурованих посилань (`rule_references`, `link_status`, `link_note`), зображення з валідацією через Pillow.
4. `testing` — сесії тестування (`by_topic`, `mixed`, `exam`, `ai_training`), фіксація питань білета (`SessionQuestion`), облік часу, серверна перевірка відповідей та захист відповідей під час активного іспиту.
5. `progress` — зведена статистика користувача та динамічне відстеження рівня засвоєння тем ПДР.
6. `ai_tutor` — сервісний шар взаємодії з абстракцією провайдерів (`GeminiAIProvider` / `MockAIProvider`), RAG-побудова контексту, 4-рівнева валідація питань, rate limits і бюджет токенів, журнал аудиту `AIGenerationLog` із фактичним обліком токенів і затримок.

---

## 2. Повна ER-діаграма системи

```mermaid
erDiagram
    User ||--o{ TestSession : "проходить"
    User ||--o| UserStatistics : "має"
    User ||--o{ TopicProgress : "відстежує"
    User ||--o{ AIGenerationLog : "генерує запити"
    User ||--o{ Question : "створює (AI)"

    RuleDocument ||--|{ RuleSection : "містить"
    RuleDocument ||--|{ RuleChunk : "індексує"
    RuleSection ||--|{ RulePoint : "складається з"
    RuleSection ||--|{ RuleChunk : "містить фрагменти"
    RuleSection ||--o{ Question : "групує"
    RuleSection ||--o{ TestSession : "фокусує"
    RuleSection ||--o{ TopicProgress : "прогрес розділу"
    RulePoint ||--o{ RuleChunk : "розбивається на"
    RuleChunk ||--o| RuleChunk : "prev_chunk"

    Question ||--o{ RulePoint : "посилається на норми"
    Question ||--|{ AnswerOption : "має варіанти"
    Question ||--o{ QuestionImage : "ілюструється"
    Question ||--o{ UserAnswer : "відповідається у тесті"
    Question ||--o{ SessionQuestion : "входить у білет"

    TestSession ||--|{ SessionQuestion : "фіксує порядок"
    TestSession ||--|{ UserAnswer : "складається з відповідей"
    AnswerOption ||--o{ UserAnswer : "обрано користувачем"

    RuleChunk {
        bigint id PK
        bigint document_id FK
        bigint section_id FK
        bigint rule_point_id FK
        varchar provision_type "rule_point | road_sign | road_marking | section_rule"
        varchar provision_code
        int chunk_index
        text text
        varchar source_hash
        varchar embedding_model
        vector_768 embedding "HNSW vector_cosine_ops"
    }

    Question {
        bigint id PK
        text text
        text explanation
        bigint section_id FK
        varchar question_type "official | ai_generated"
        varchar ai_status "pending | approved | rejected"
        varchar link_status "verified | needs_review | unlinked"
        jsonb rule_references
        bigint created_by_id FK
        boolean is_active
    }

    AIGenerationLog {
        bigint id PK
        bigint user_id FK
        varchar request_type "question_generation | explanation | consultation"
        varchar status "success | empty_response | safety_blocked | timeout | rate_limited | validation_failed | insufficient_context | provider_error"
        varchar provider "gemini | mock"
        boolean is_mock
        varchar model_name
        int prompt_tokens
        int completion_tokens
        int duration_ms
        jsonb retrieved_points
        boolean is_successful
    }
```

---

## 3. Архітектура RAG-пошуку

```mermaid
flowchart LR
    Q["Запит учня"] --> N["Нормалізація + коди пунктів + синоніми"]
    N --> E["Embedding запиту (gemini-embedding-001 / mock)"]
    E --> V["pgvector CosineDistance + фільтр section_id"]
    N --> L["Лексичний пошук + точний збіг коду"]
    V --> H["Гібридне ранжування (0.82 vec + 0.18 lex + code_boost)"]
    L --> H
    H --> T{"Поріг RAG_MIN_SIMILARITY >= 0.64?"}
    T -- Ні --> R["Відмова без виклику LLM (insufficient_context)"]
    T -- Так --> C["ContextBuilder -> структуровані теги даних"]
    C --> LLM["AIProvider (Gemini / Mock) + аудит токенів"]
```

---

## 4. Критичні архітектурні принципи

1. **Ізоляція підрахунку балів та екзаменаційних відповідей від клієнта і ШІ:** Правильність кожної відповіді, дострокове завершення при 3-й помилці та підсумковий результат встановлюються виключно Django-сервером. Під час активного іспиту серіалізатори та API розбору (`QuestionResultView`, `ExplainMistakeAPIView`) приховують правильні відповіді та пояснення.
2. **RAG як єдине джерело істини ПДР:** Консультація (у т.ч. в режимі «Усі розділи») та пояснення помилок отримують лише реально знайдені фрагменти з PostgreSQL (без фіксованого зрізу `[:15]` та без загальної заглушки).
3. **Модерація та багаторівнева валідація AI-питань:** Згенеровані питання проходять структурну, БД-нормативну, числову та семантичну перевірку і зберігаються у статусі `pending` до схвалення адміністратором.
4. **Прозорий аудит та захист від зловживань:** Кожен виклик (успішний чи помилковий, включно з порожніми відповідями і таймаутами) фіксується в `AIGenerationLog` із реальними лічильниками токенів (`prompt_tokens`, `completion_tokens`) та `duration_ms`; діють rate limits і добовий бюджет.
