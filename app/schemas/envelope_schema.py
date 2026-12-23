# luxarch:api-envelope asset v1 - DO NOT edit this marker line; it is how repo.emitted_assets_current knows your copy is current. Re-emit with `luxarch --emit api-envelope`.
"""The ONE success envelope and the ONE error model of a JSON API. `luxarch --emit api-envelope`.

Drop this in at `app/schemas/envelope_schema.py`. Every route under `app/api/v<N>/routers/` answers a
success as `DataResponse[T]`, and every error, whoever raises it, as `ErrorResponse`:

    @router.get("/customers/{customer_id}", response_model=DataResponse[CustomerOut])
    async def get_customer(...) -> DataResponse[CustomerOut]:
        return DataResponse(data=await customer_view_service.get(...))

    @router.get("/customers", response_model=DataResponse[CustomerList])   # a page inside data
    app = FastAPI(..., responses=ERROR_RESPONSES)

`fw.api_contract_envelope` reds a JSON route whose response model is not `DataResponse[...]` (or a
subclass of it), and `fw.api_contract_errors` an app whose errors are not shaped by the emitted
exception handler (`luxarch --emit exception-handler`, v7 or later). See `--playbook api-contract`.

## The shapes

A success is `{"data": <T>}`: one key, whatever the route returns, so a client decodes every answer
the same way and a field added beside `data` later (a cursor, a warning) is not a breaking change. A
page is `DataResponse[PaginatedResponse[ItemOut]]` (`luxarch --emit paginated-response`).

An error is `{"error": "<CODE>", "message": "<text>", "errors": [{"loc": "body.email", "type":
"missing"}], "request_id": "<id or null>"}` at every status: `error` is a stable machine code
(`VALIDATION_ERROR` for a 422 the request's validation raised, `INTERNAL_ERROR` for an unexpected 500,
`NOT_FOUND`, `TOO_MANY_REQUESTS`, … for an `HTTPException` by its status), `message` is for a person,
`errors` names each invalid field by its path and kind (never the value sent), and `request_id` ties
the answer to the server's log line. The exception handler builds these bodies; this module is the
schema the OpenAPI spec publishes for them.

`ERROR_RESPONSES` documents that model for every 4XX and 5XX answer. Pass it to the app
(`FastAPI(responses=ERROR_RESPONSES)`): FastAPI then publishes it on every route and drops its own
`HTTPValidationError` (`{"detail": [...]}`), which the handler never sends.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class DataResponse[T](BaseModel):
    """Every success body of the JSON API: the route's payload under `data`."""

    data: T


class FieldError(BaseModel):
    """One invalid field of a rejected request: where it is and what kind of error, never its value."""

    loc: str
    type: str


class ErrorResponse(BaseModel):
    """Every error body of the JSON API, at every status."""

    error: str
    message: str
    errors: list[FieldError] = Field(default_factory=list)
    request_id: str | None = None


ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    "4XX": {"model": ErrorResponse, "description": "Client error"},
    "5XX": {"model": ErrorResponse, "description": "Server error"},
}
