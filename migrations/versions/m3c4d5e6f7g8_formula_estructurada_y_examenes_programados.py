"""formula_estructurada_y_examenes_programados

Revision ID: m3c4d5e6f7g8
Revises: l2b3c4d5e6f7
Create Date: 2026-11-28 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'm3c4d5e6f7g8'
down_revision = 'l2b3c4d5e6f7'
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    inspector = sa.inspect(conn)

    # 1. Agregar receta_items_json a consultas_medicas
    columnas_consultas = [c['name'] for c in inspector.get_columns('consultas_medicas')]
    if 'receta_items_json' not in columnas_consultas:
        op.add_column('consultas_medicas', sa.Column('receta_items_json', sa.Text(), nullable=True))

    # 2. Agregar fecha_programada y observaciones a examenes_laboratorio
    columnas_examenes = [c['name'] for c in inspector.get_columns('examenes_laboratorio')]
    if 'fecha_programada' not in columnas_examenes:
        op.add_column('examenes_laboratorio', sa.Column('fecha_programada', sa.DateTime(timezone=True), nullable=True))
    if 'observaciones' not in columnas_examenes:
        op.add_column('examenes_laboratorio', sa.Column('observaciones', sa.Text(), nullable=True))


def downgrade():
    conn = op.get_bind()
    inspector = sa.inspect(conn)

    columnas_consultas = [c['name'] for c in inspector.get_columns('consultas_medicas')]
    if 'receta_items_json' in columnas_consultas:
        op.drop_column('consultas_medicas', 'receta_items_json')

    columnas_examenes = [c['name'] for c in inspector.get_columns('examenes_laboratorio')]
    if 'observaciones' in columnas_examenes:
        op.drop_column('examenes_laboratorio', 'observaciones')
    if 'fecha_programada' in columnas_examenes:
        op.drop_column('examenes_laboratorio', 'fecha_programada')
