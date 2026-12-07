from rest_framework import status
from rest_framework.exceptions import APIException


class AIError(APIException):
    """Базовий виняток сервісного шару AI Tutor з контрольованим HTTP-статусом."""

    status_code = status.HTTP_502_BAD_GATEWAY
    default_detail = "Сталася помилка під час звернення до сервісу ШІ."
    default_code = "ai_error"

    def __init__(self, detail=None, code=None, log_status="provider_error"):
        self.log_status = log_status
        super().__init__(detail=detail or self.default_detail, code=code or self.default_code)


class AIValidationError(AIError):
    status_code = status.HTTP_400_BAD_REQUEST
    default_detail = "Некоректні вхідні параметри для AI-запиту."
    default_code = "ai_validation_error"

    def __init__(self, detail=None, code=None, log_status="validation_failed"):
        super().__init__(detail=detail, code=code, log_status=log_status)


class AIProviderUnavailableError(AIError):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = "Сервіс ШІ тимчасово недоступний. Спробуйте пізніше."
    default_code = "ai_provider_unavailable"

    def __init__(self, detail=None):
        super().__init__(detail=detail, log_status="provider_error")


class AITimeoutError(AIError):
    status_code = status.HTTP_504_GATEWAY_TIMEOUT
    default_detail = "Перевищено час очікування відповіді від сервісу ШІ."
    default_code = "ai_timeout"

    def __init__(self, detail=None):
        super().__init__(detail=detail, log_status="timeout")


class AIRateLimitError(AIError):
    status_code = status.HTTP_429_TOO_MANY_REQUESTS
    default_detail = "Перевищено ліміт запитів або добову квоту ШІ. Спробуйте пізніше."
    default_code = "ai_rate_limited"

    def __init__(self, detail=None):
        super().__init__(detail=detail, log_status="rate_limited")


class AISafetyBlockedError(AIError):
    status_code = status.HTTP_422_UNPROCESSABLE_ENTITY
    default_detail = "Запит або відповідь заблоковано політикою безпеки моделі."
    default_code = "ai_safety_blocked"

    def __init__(self, detail=None):
        super().__init__(detail=detail, log_status="safety_blocked")


class AIInvalidResponseError(AIError):
    status_code = status.HTTP_502_BAD_GATEWAY
    default_detail = "Модель повернула порожню або некоректну відповідь."
    default_code = "ai_invalid_response"

    def __init__(self, detail=None, log_status="empty_response"):
        super().__init__(detail=detail, log_status=log_status)


class AIQuestionValidationError(AIError):
    status_code = status.HTTP_422_UNPROCESSABLE_ENTITY
    default_detail = "Згенероване питання не пройшло багаторівневу нормативну перевірку."
    default_code = "ai_question_validation_failed"

    def __init__(self, detail=None):
        super().__init__(detail=detail, log_status="validation_failed")
