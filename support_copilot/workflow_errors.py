"""Errors shared by the review and incident workflows."""


class NotFound(Exception):
    pass


class Conflict(Exception):
    pass


class InvalidReview(Exception):
    pass
