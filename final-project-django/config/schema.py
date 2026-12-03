"""OpenAPI descriptions for the existing flat DRF error responses."""

from drf_spectacular.utils import OpenApiResponse


def detail_error(description):
    return OpenApiResponse(
        response={
            "type": "object",
            "required": ["detail"],
            "properties": {"detail": {"type": "string"}},
        },
        description=description,
    )


def validation_error(description):
    messages = {"type": "array", "items": {"type": "string"}}
    return OpenApiResponse(
        response={
            "anyOf": [
                {
                    "type": "object",
                    "additionalProperties": {"anyOf": [{"type": "string"}, messages]},
                },
                messages,
            ]
        },
        description=description,
    )
