from fastapi import HTTPException
from openai import APIError as OpenAIAPIError
from google.genai.errors import APIError as GoogleAPIError
import traceback

from llmai.shared.errors import BaseError as LLMAIBaseError

# Provider errors (billing caps, quota, outages) used to reach users verbatim,
# e.g. Google's "exceeded its monthly spending cap ... aistudio.google.com".
# The real error is still printed to the logs via the traceback.
USER_FACING_LLM_ERROR = (
    "Presentation AI is temporarily unavailable. Please try again in a few minutes."
)


def handle_llm_client_exceptions(e: Exception) -> HTTPException:
    traceback.print_exc()
    if isinstance(e, HTTPException):
        return e
    if isinstance(e, LLMAIBaseError):
        status = e.status_code if isinstance(e.status_code, int) else 500
        if status < 500:
            status = 503 if status in (401, 402, 403, 429) else status
        return HTTPException(status_code=status, detail=USER_FACING_LLM_ERROR)
    if isinstance(e, (OpenAIAPIError, GoogleAPIError)):
        return HTTPException(status_code=503, detail=USER_FACING_LLM_ERROR)
    return HTTPException(status_code=500, detail=USER_FACING_LLM_ERROR)
