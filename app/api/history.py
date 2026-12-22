from fastapi import APIRouter

from database import (
    list_history,
)

router = APIRouter()


@router.get("/api/history")
def history(limit: int = 50):
    items = list_history(limit=limit)
    return {
        "status": "ok",
        "items": items,
        "count": len(items),
    }
