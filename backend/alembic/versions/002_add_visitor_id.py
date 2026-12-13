"""Add visitor_id to projects and scans and scope project uniqueness per visitor

Revision ID: 002_add_visitor_id
Revises: 001_initial_schema
Create Date: 2026-12-13 23:55:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = '002_add_visitor_id'
down_revision: Union[str, None] = '001_initial_schema'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Projects: add nullable visitor_id and replace global unique name index with (visitor_id, name)
    with op.batch_alter_table('projects') as batch_op:
        batch_op.add_column(sa.Column('visitor_id', sa.String(length=36), nullable=True))
        batch_op.drop_index('ix_projects_name')
        batch_op.create_index(op.f('ix_projects_name'), ['name'], unique=False)
        batch_op.create_index(op.f('ix_projects_visitor_id'), ['visitor_id'], unique=False)
        batch_op.create_unique_constraint('uq_projects_visitor_name', ['visitor_id', 'name'])

    # 2. Scans: add nullable visitor_id with index
    with op.batch_alter_table('scans') as batch_op:
        batch_op.add_column(sa.Column('visitor_id', sa.String(length=36), nullable=True))
        batch_op.create_index(op.f('ix_scans_visitor_id'), ['visitor_id'], unique=False)


def downgrade() -> None:
    with op.batch_alter_table('scans') as batch_op:
        batch_op.drop_index(op.f('ix_scans_visitor_id'))
        batch_op.drop_column('visitor_id')

    with op.batch_alter_table('projects') as batch_op:
        batch_op.drop_constraint('uq_projects_visitor_name', type_='unique')
        batch_op.drop_index(op.f('ix_projects_visitor_id'))
        batch_op.drop_index(op.f('ix_projects_name'))
        batch_op.create_index(op.f('ix_projects_name'), ['name'], unique=True)
        batch_op.drop_column('visitor_id')
