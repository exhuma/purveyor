"""
The errors the library raises for its callers.
"""


class PurveyorError(Exception):
    """
    Base class. The message is safe to show to the user.
    """


class NotFoundError(PurveyorError):
    """
    The object does not exist, or the user must not know that it does.
    """


class ForbiddenError(PurveyorError):
    """
    The user can see the object but may not do this with it.
    """


class ConflictError(PurveyorError):
    """
    The change contradicts the stored state, such as a name in use.
    """


class InvalidError(PurveyorError):
    """
    A value breaks a rule, whatever the stored state is.
    """
