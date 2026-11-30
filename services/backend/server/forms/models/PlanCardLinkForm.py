from opengsync_db import models

from ...components import inputs
from ..HTMXForm import HTMXForm


class PlanCardLinkForm(HTMXForm):
    """Request and pool pickers of the planning board's link editor.

    Only the fields are used (rendered inline on a card); saving is done by the board's routes.
    """

    seq_request_id = inputs.searchable.SearchableInputField("Request", route="search_seq_requests", required=False)
    pool_id = inputs.searchable.SearchableInputField("Pool", route="search_pools", required=False)

    def __init__(self, pool_design: models.PoolDesign) -> None:
        super().__init__()
        if pool_design.seq_request is not None:
            self.seq_request_id.set_selected(pool_design.seq_request.id, pool_design.seq_request.search_name())
        if pool_design.pool is not None:
            self.pool_id.set_selected(pool_design.pool.id, pool_design.pool.search_name())
