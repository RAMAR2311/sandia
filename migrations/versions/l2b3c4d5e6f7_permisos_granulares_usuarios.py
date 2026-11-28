"""permisos_granulares_usuarios

Revision ID: l2b3c4d5e6f7
Revises: k1f2a3b4c5d6
Create Date: 2026-11-28 11:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'l2b3c4d5e6f7'
down_revision = 'k1f2a3b4c5d6'
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    inspector = sa.inspect(conn)

    columnas_usuarios = [c['name'] for c in inspector.get_columns('usuarios')]
    
    if 'permisos_json' not in columnas_usuarios:
        op.add_column('usuarios', sa.Column('permisos_json', sa.Text(), nullable=True, server_default='{}'))


def downgrade():
    conn = op.get_bind()
    inspector = sa.inspect(conn)

    columnas_usuarios = [c['name'] for c in inspector.get_columns('usuarios')]
    
    if 'permisos_json' in columnas_usuarios:
        op.drop_column('usuarios', 'permisos_json')
