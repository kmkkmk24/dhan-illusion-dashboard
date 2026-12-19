"""index options engine: index_setups table and index-trade fields on trades

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-29 12:00:00

Index options engine (Nifty options buying): index_setups (setup lifecycle, the option plan
at detection, alert state and forward-tested outcome) and the trade-management fields on
trades (horizon, stage, T2, T1 quantity, open quantity, spot levels, timestamps, setup link).
Idempotent like 0002: SQLite commits DDL per statement, so a half-applied run can resume.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0003'
down_revision: Union[str, None] = '0002'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if not insp.has_table('index_setups'):
        op.create_table(
            'index_setups',
            sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
            sa.Column('underlying', sa.String(length=10), nullable=False),
            sa.Column('horizon', sa.String(length=12), nullable=False),
            sa.Column('session', sa.Date(), nullable=False),
            sa.Column('setup_type', sa.String(length=10), nullable=False),
            sa.Column('direction', sa.String(length=2), nullable=False),
            sa.Column('status', sa.String(length=12), nullable=False),
            sa.Column('active', sa.Boolean(), nullable=False),
            sa.Column('dedupe_key', sa.String(length=80), nullable=False),
            sa.Column('bar_time', sa.String(length=20), nullable=True),
            sa.Column('detected_at', sa.DateTime(), nullable=True),
            sa.Column('triggered_at', sa.DateTime(), nullable=True),
            sa.Column('trigger', sa.Float(), nullable=True),
            sa.Column('level', sa.Float(), nullable=True),
            sa.Column('spot_sl', sa.Float(), nullable=True),
            sa.Column('spot_t1', sa.Float(), nullable=True),
            sa.Column('spot_t2', sa.Float(), nullable=True),
            sa.Column('score', sa.Float(), nullable=True),
            sa.Column('day_type', sa.String(length=12), nullable=True),
            sa.Column('expiry_day', sa.Boolean(), nullable=True),
            sa.Column('expiry', sa.Date(), nullable=True),
            sa.Column('strike', sa.Float(), nullable=True),
            sa.Column('option_security_id', sa.String(length=20), nullable=True),
            sa.Column('entry_premium', sa.Float(), nullable=True),
            sa.Column('premium_sl', sa.Float(), nullable=True),
            sa.Column('premium_t1', sa.Float(), nullable=True),
            sa.Column('premium_t2', sa.Float(), nullable=True),
            sa.Column('lot_size', sa.Integer(), nullable=True),
            sa.Column('suggested_lots', sa.Integer(), nullable=True),
            sa.Column('detail', sa.Text(), nullable=True),
            sa.Column('alerted', sa.String(length=12), nullable=True),
            sa.Column('trade_id', sa.Integer(), nullable=True),
            sa.Column('eval_status', sa.String(length=12), nullable=True),
            sa.Column('result_r', sa.Float(), nullable=True),
            sa.Column('mfe_r', sa.Float(), nullable=True),
            sa.Column('mae_r', sa.Float(), nullable=True),
            sa.Column('t1_hit', sa.Boolean(), nullable=True),
            sa.Column('exit_at', sa.DateTime(), nullable=True),
            sa.Column('created_at', sa.DateTime(), nullable=True),
            sa.Column('updated_at', sa.DateTime(), nullable=True),
            sa.PrimaryKeyConstraint('id'),
        )
    have_idx = {i['name'] for i in sa.inspect(op.get_bind()).get_indexes('index_setups')}
    with op.batch_alter_table('index_setups', schema=None) as batch_op:
        for name, cols, unique in (('ix_index_setups_session', ['session'], False),
                                   ('ix_index_setups_dedupe_key', ['dedupe_key'], True),
                                   ('ix_index_setups_eval_status', ['eval_status'], False),
                                   ('idx_index_setups_active', ['active', 'horizon'], False)):
            if name not in have_idx:
                batch_op.create_index(name, cols, unique=unique)

    have_cols = {c['name'] for c in insp.get_columns('trades')}
    new_cols = [
        sa.Column('horizon', sa.String(length=12), nullable=True),
        sa.Column('stage', sa.String(length=16), nullable=True),
        sa.Column('t2_price', sa.Float(), nullable=True),
        sa.Column('t1_qty', sa.Integer(), nullable=True),
        sa.Column('open_qty', sa.Integer(), nullable=True),
        sa.Column('spot_entry', sa.Float(), nullable=True),
        sa.Column('spot_sl', sa.Float(), nullable=True),
        sa.Column('entry_at', sa.DateTime(), nullable=True),
        sa.Column('exit_at', sa.DateTime(), nullable=True),
        sa.Column('index_setup_id', sa.Integer(), nullable=True),
    ]
    missing = [c for c in new_cols if c.name not in have_cols]
    if missing:
        with op.batch_alter_table('trades', schema=None) as batch_op:
            for col in missing:
                batch_op.add_column(col)
            if 'index_setup_id' not in have_cols:
                batch_op.create_index('ix_trades_index_setup_id', ['index_setup_id'], unique=False)
                batch_op.create_foreign_key('fk_trades_index_setup_id', 'index_setups', ['index_setup_id'], ['id'])


def downgrade() -> None:
    with op.batch_alter_table('trades', schema=None) as batch_op:
        batch_op.drop_constraint('fk_trades_index_setup_id', type_='foreignkey')
        batch_op.drop_index('ix_trades_index_setup_id')
        for name in ('index_setup_id', 'exit_at', 'entry_at', 'spot_sl', 'spot_entry',
                     'open_qty', 't1_qty', 't2_price', 'stage', 'horizon'):
            batch_op.drop_column(name)
    with op.batch_alter_table('index_setups', schema=None) as batch_op:
        batch_op.drop_index('idx_index_setups_active')
        batch_op.drop_index('ix_index_setups_eval_status')
        batch_op.drop_index('ix_index_setups_dedupe_key')
        batch_op.drop_index('ix_index_setups_session')
    op.drop_table('index_setups')
