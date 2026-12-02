"""POST /search: hybrid search within the caller's tenant (the tenant comes only from the token, I1)."""

from fastapi import APIRouter, Depends

from common.security import Principal, get_principal
from retrieval_service import search as search_module
from retrieval_service.schemas import SearchRequest, SearchResponse

router = APIRouter(tags=["search"])


@router.post("/search")
def search(req: SearchRequest, principal: Principal = Depends(get_principal)) -> SearchResponse:
    """Run the hybrid search pipeline (a plain def: FastAPI runs the blocking work in a thread)."""
    return search_module.run_search(req, principal.tenant_id)
