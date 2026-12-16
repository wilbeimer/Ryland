class InvalidCourseError(Exception):
    pass


class InvalidWeekError(Exception):
    pass


class DuplicateWeekError(InvalidWeekError):
    pass


class InvalidAssignmentError(Exception):
    pass


class InvalidQuizError(Exception):
    pass


class InvalidSubmissionError(Exception):
    pass


class InvalidUserError(Exception):
    pass


class DuplicateUsernameError(InvalidUserError):
    pass


class DuplicateEmailError(InvalidUserError):
    pass


class DailyLlmLimitReached(Exception):
    """The per-user or global daily Anthropic call cap is already met."""
