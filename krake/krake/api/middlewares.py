"""This modules defines aiohttp middlewares for the Krake HTTP API"""

import asyncio
import json

from aiohttp import web, hdrs

from etcd3.errors import (
    ErrNoLeader,
    ErrTimeout,
    ErrTimeoutDueToConnectionLost,
    ErrTimeoutDueToLeaderFail,
    ErrUnhealthy,
)
from krake.api.helpers import HttpProblemError, HttpProblem, HttpProblemTitle

from .database import TransactionError

TRANSIENT_ETCD_ERRORS = (
    ErrTimeout,
    ErrTimeoutDueToConnectionLost,
    ErrTimeoutDueToLeaderFail,
    ErrNoLeader,
    ErrUnhealthy,
)


def retry_transaction(retry=1):
    """Middleware factory for database retry handling.

    A :class:`.database.TransactionError` or a transient etcd timeout retries
    the request handler. A remaining transaction conflict becomes *409
    Conflict*. A remaining etcd timeout is raised to the caller.

    Args:
        retry (int, optional): Number of retries after a failed database
            transaction or a transient etcd timeout.

    Returns:
        coroutine: aiohttp middleware handling database retries.

    """

    # TODO: Maybe we can share the TCP connection pool across all HTTP
    #     handlers (like for SQLAlchemy engines)
    @web.middleware
    async def retry_transaction_middleware(request, handler):
        for attempt in range(retry + 1):
            try:
                return await handler(request)
            except TransactionError as err:
                request.app.logger.warning("Transaction failed (%s)", err)
            except TRANSIENT_ETCD_ERRORS as err:
                request.app.logger.warning("Database request timed out (%s)", err)
                if attempt == retry:
                    raise

        problem = HttpProblem(
            detail="Concurrent writes to database",
            title=HttpProblemTitle.TRANSACTION_ERROR,
        )
        raise HttpProblemError(web.HTTPConflict, problem)

    return retry_transaction_middleware


def error_log():
    """Log unexpected exceptions raised by request handlers.

    HTTP exceptions, API problem responses and cancelled requests are
    reraised. Other exceptions are written to the application logger
    with a traceback and then reraised.

    Returns:
        aiohttp middleware that logs unexpected handler exceptions.

    """

    @web.middleware
    async def logging_middleware(request, handler):
        try:
            return await handler(request)
        except (web.HTTPException, HttpProblemError, asyncio.CancelledError):
            raise
        except Exception as err:
            request.app.logger.exception(err)
            raise

    return logging_middleware


def problem_response(problem_base_url=None):
    """Middleware factory for HTTP exceptions in request handlers

    Args:
        problem_base_url (str, optional): Base URL of the Krake documentation where
            HTTP problems are explained in detail.

    Returns:
        aiohttp middleware catching HttpProblemError or HTTPException based exception
        transforming the excpetion text to the :class:`.helpers.HttpProblem`
        (RFC 7807 Problem representation of failure) and reraising the exception.

    """

    @web.middleware
    async def problem_middleware(request, handler):
        try:
            return await handler(request)
        except web.HTTPException as e:
            problem = HttpProblem(status=e.status_code, detail=e.text)
            e.text = json.dumps(problem.serialize())
            e.content_type = "application/problem+json"
            raise

        except HttpProblemError as e:
            if all(
                [
                    e.problem.type == HttpProblem.type,
                    e.problem.title,
                    problem_base_url,
                ]
            ):
                e.problem.type = "#".join([problem_base_url, e.problem.title.value])

            if not e.problem.status:
                e.problem.status = e.exc.status_code

            if not e.problem.detail:
                e.problem.detail = e.exc().text

            raise e.exc(
                text=json.dumps(e.problem.serialize()),
                content_type="application/problem+json",
            )

    return problem_middleware


def authentication(authenticators, allow_anonymous):
    """Middleware factory authenticating every request.

    The concrete implementation is delegated to the passed asynchronous
    authenticator function (see :mod:`krake.api.auth` for details). This
    function returns the username for an incoming request. If the request is
    unauthenticated -- meaning the authenticator returns None --
    ``system:anonymous`` is used as username.

    The username is registered under the ``user`` key of the incoming request.

    Anonymous requests can be allowed. If no authenticator authenticates the
    incoming request, "system:anonymous" is assigned as user for the request.
    This behavior can be disabled. In that case "401 Unauthorized" is raised
    if an request is not authenticated by any authenticator.

    Args:
        authenticators (List[callable]): List if asynchronous function
            returning the username for a given request.
        allow_anonymous (bool): If True, anonymous (unauthenticated) requests
            are allowed.

    Returns:
        aiohttp middleware loading a username for every incoming HTTP request.

    """

    @web.middleware
    async def auth_middleware(request, handler):
        user = None

        for authenticator in authenticators:
            user = await authenticator(request)
            if user is not None:
                break

        if user is None:
            # Set OPTIONS requests (only directed to the CORS handler) to be received,
            # even if authentication mechanisms are used.
            if not allow_anonymous and request.method != hdrs.METH_OPTIONS:
                raise web.HTTPUnauthorized(reason="No user has been authenticated.")
            user = "system:anonymous"

        request["user"] = user

        return await handler(request)

    return auth_middleware
