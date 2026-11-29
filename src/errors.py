"""All exceptions for RenfeBot"""

class RenfeBotException(BaseException):
    """Base exception for the rest of the program"""
    pass


class StationNotFound(RenfeBotException):
    """Raise when the station provided is not found at the Stations file"""
    pass

class InvalidDWRToken(RenfeBotException):
    """Raise when the DWR token provided is invalid"""
    pass

class InvalidTrainRideFilter(RenfeBotException):
    """Raise when the filter input by the user didn't return any result, available or not"""
    pass
class OuigoUnavailable(RenfeBotException):
    """Raise when Ouigo's trains can't be read right now (no browser, timeout...)"""
    pass

class OuigoBlocked(OuigoUnavailable):
    """Raise when Ouigo answers with a block or a bot check. We stop, we never try to get past it"""
    pass
