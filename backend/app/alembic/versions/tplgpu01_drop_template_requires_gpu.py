"""Keep vm_templates.requires_gpu.

Originally this revision dropped the column when upstream moved GPU
selection off the template. This fork keeps the「範本需要 GPU」policy
(clone/request 時強制選 GPU), and tplgpu02 later re-adds the column with
server_default=false. Dropping it here destroyed every existing true value
for databases that upgraded through this chain, and tplgpu02 could not
recover them.

The upgrade is therefore a no-op: the column already exists (added by
tplext01) and its values must survive. tplgpu02's _has_column check then
skips re-adding it. Databases that already ran the old drop keep the
re-added false default from tplgpu02 and must re-check「需要 GPU」by hand.

Revision ID: tplgpu01_drop_requires_gpu
Revises: ce02_drop_env_code
Create Date: 2026-08-31
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "tplgpu01_drop_requires_gpu"
down_revision = "ce02_drop_env_code"
branch_labels = None
depends_on = None


def _has_column() -> bool:
    inspector = sa.inspect(op.get_bind())
    return any(
        col["name"] == "requires_gpu" for col in inspector.get_columns("vm_templates")
    )


def upgrade() -> None:
    # Intentionally do not drop requires_gpu: see the module docstring.
    pass


def downgrade() -> None:
    # The previous revision also has the column. Only restore it when an
    # earlier run of the old upgrade actually dropped it.
    if _has_column():
        return
    op.add_column(
        "vm_templates",
        sa.Column(
            "requires_gpu",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
