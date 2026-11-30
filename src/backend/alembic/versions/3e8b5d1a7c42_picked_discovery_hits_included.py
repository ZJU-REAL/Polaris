"""library_papers: papers picked from a search are in the library, not candidates

"Add to library" on the search results stored the membership as ``candidate``. Candidates
are the papers a literature task has found but not yet scored, so the Papers list and the
library counts leave them out: the dialog said "added 2" and the two papers never showed
up. A paper the user picked by hand is a manual addition (``included``), the same as one
added by DOI or arXiv id.

The pick is recorded on the search hit (``status = 'promoted'``, ``paper_id``) of a run that
belongs to the library, so the memberships it created can be found exactly. Only those that
are still ``candidate`` change: a membership that a literature task has since scored or
summarised keeps its status.

Revision ID: 3e8b5d1a7c42
Revises: 7a2c4e8b1f60
Create Date: 2026-12-01 10:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "3e8b5d1a7c42"
down_revision: str | None = "7a2c4e8b1f60"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE library_papers
        SET status = 'included', trash_reason = NULL
        WHERE status = 'candidate'
          AND EXISTS (
            SELECT 1
            FROM literature_search_hits h
            JOIN literature_search_runs r ON r.id = h.run_id
            WHERE h.status = 'promoted'
              AND h.paper_id = library_papers.paper_id
              AND r.library_id = library_papers.library_id
          )
        """
    )


def downgrade() -> None:
    # One-way data fix: the old status is what made the papers invisible.
    pass
