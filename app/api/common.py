from fastapi.responses import JSONResponse


def failure(message, code=422):
    return JSONResponse({"status": "error", "message": str(message)}, status_code=code)
