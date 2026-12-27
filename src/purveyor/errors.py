"""
The errors the library raises for its callers.
"""


class PurveyorError(Exception):
    """
    Base class. The message is safe to show to the user.
    """


class UnauthorizedError(PurveyorError):
    """
    The request does not prove who sends it.
    """


class UnavailableError(PurveyorError):
    """
    Another server is needed for this and does not answer.
    """


class NotFoundError(PurveyorError):
    """
    The object does not exist, or the user must not know that it does.
    """


class ForbiddenError(PurveyorError):
    """
    The user can see the object but may not do this with it.
    """


class CrossSiteError(ForbiddenError):
    """
    The request may come from another website that the user has open.
    """


class ConflictError(PurveyorError):
    """
    The change contradicts the stored state, such as a name in use.
    """


class InvalidError(PurveyorError):
    """
    A value breaks a rule, whatever the stored state is.
    """
