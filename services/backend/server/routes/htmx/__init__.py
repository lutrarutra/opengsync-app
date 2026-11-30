from fastapi import APIRouter, Depends


from . import (
    admin,
    auth,
    actions,
    seq_requests,
    events,
    workflows,
    lab_preps,
    projects,
    samples,
    experiments,
    share_tokens,
    users,
    sequencers,
    affiliations,
    pools,
    groups,
    files,
    libraries,
    comments,
    flow_cell_design,
    pool_design,
    plan_board,
    dilutions,
    protocols,
    kits,
    lanes,
    seq_runs,
    index_kits,
    adapters,
    feature_kits,
    features,
    api_tokens,
    passkeys,
    chat,
    search,
    status,
    column_values,
)

router = APIRouter(prefix="/htmx", tags=["pages", "htmx"])
router.include_router(auth.router)
# Logged-in users, or registration/activation tokens (checked by the route)
router.include_router(column_values.router)
router.include_router(files.router, dependencies=[])
router.include_router(files.share_files_router)
router.include_router(workflows.router, dependencies=[Depends(auth.dependencies.require_user_id)])
router.include_router(seq_requests.router, dependencies=[Depends(auth.dependencies.require_user_id)])
router.include_router(lab_preps.router, dependencies=[Depends(auth.dependencies.require_insider)])
router.include_router(events.router, dependencies=[Depends(auth.dependencies.require_user_id)])
router.include_router(projects.router, dependencies=[Depends(auth.dependencies.require_user_id)])
router.include_router(pools.router, dependencies=[Depends(auth.dependencies.require_user_id)])
router.include_router(samples.router, dependencies=[Depends(auth.dependencies.require_user_id)])
router.include_router(experiments.router, dependencies=[Depends(auth.dependencies.require_user_id)])
router.include_router(sequencers.router, dependencies=[Depends(auth.dependencies.require_user_id)])
router.include_router(share_tokens.router, dependencies=[Depends(auth.dependencies.require_user_id)])
router.include_router(users.router, dependencies=[Depends(auth.dependencies.require_user_id)])
router.include_router(passkeys.router, dependencies=[Depends(auth.dependencies.require_user_id)])
router.include_router(affiliations.router, dependencies=[Depends(auth.dependencies.require_user_id)])
router.include_router(groups.router, dependencies=[Depends(auth.dependencies.require_user_id)])
router.include_router(libraries.router, dependencies=[Depends(auth.dependencies.require_user_id)])
router.include_router(comments.router, dependencies=[Depends(auth.dependencies.require_user_id)])
router.include_router(flow_cell_design.router, dependencies=[Depends(auth.dependencies.require_insider)])
router.include_router(pool_design.router, dependencies=[Depends(auth.dependencies.require_insider)])
router.include_router(plan_board.router, dependencies=[Depends(auth.dependencies.require_insider)])
router.include_router(dilutions.router, dependencies=[Depends(auth.dependencies.require_user_id)])
router.include_router(protocols.router, dependencies=[Depends(auth.dependencies.require_user_id)])
router.include_router(kits.router, dependencies=[Depends(auth.dependencies.require_user_id)])
router.include_router(lanes.router, dependencies=[Depends(auth.dependencies.require_user_id)])
router.include_router(seq_runs.router, dependencies=[Depends(auth.dependencies.require_user_id)])
router.include_router(actions.router, dependencies=[Depends(auth.dependencies.require_user_id)])
router.include_router(index_kits.router, dependencies=[Depends(auth.dependencies.require_user_id)])
router.include_router(adapters.router, dependencies=[Depends(auth.dependencies.require_user_id)])
router.include_router(feature_kits.router, dependencies=[Depends(auth.dependencies.require_user_id)])
router.include_router(features.router, dependencies=[Depends(auth.dependencies.require_user_id)])
router.include_router(status.router, dependencies=[Depends(auth.dependencies.require_insider)])
router.include_router(api_tokens.router, dependencies=[Depends(auth.dependencies.require_user_id)])
router.include_router(admin.router)
router.include_router(chat.router, dependencies=[Depends(auth.dependencies.require_user_id)])
router.include_router(search.router, dependencies=[Depends(auth.dependencies.require_insider)])
