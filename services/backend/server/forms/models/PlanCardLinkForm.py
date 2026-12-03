from opengsync_db import models

from ...components import inputs
from ..HTMXForm import HTMXForm


class PlanCardLinkForm(HTMXForm):
    """Pool picker of the planning board's link editor (the request is the pool's).

    Only the fields are used (rendered inline on a card); saving is done by the board's routes.
    """

    pool_id = inputs.searchable.SearchableInputField("Pool", route="search_pools", required=False)

    def __init__(self, pool_design: models.PoolDesign) -> None:
        super().__init__()
        if pool_design.pool is not None:
            self.pool_id.set_selected(pool_design.pool.id, pool_design.pool.search_name())
