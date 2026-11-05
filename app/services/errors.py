class ServiceError(Exception):
    """서비스 계층의 업무 규칙 오류. API 계층이 HTTP 상태 코드로 바꾼다."""


class NotFoundError(ServiceError):
    pass


class ConflictError(ServiceError):
    pass


class InvalidTransitionError(ConflictError):
    pass


class DependencyCycleError(ConflictError):
    pass


class SkipConfirmationError(ConflictError):
    pass
