"""Record the safety level Flickr currently holds for each uploaded photo.

FramePost uploads nearly everything as "safe", but Flickr re-rates photos afterwards:
on 8 Dec 2026, 99 of 227 uploads read back as moderate. A moderate photo is hidden
from logged-out visitors (its page asks them to sign in, and it is missing from the
public photostream), so the rating decides who can see the photo and where a link to
it can usefully be shared. posts.safety_level is what we asked for; this is what
Flickr says. 0 = safe, 1 = moderate, 2 = restricted, NULL = never read.

Revision ID: 0043_flickr_safety_level
Revises: 0042_performance_wordings
"""
from alembic import op
import sqlalchemy as sa

revision = "0043_flickr_safety_level"
down_revision = "0042_performance_wordings"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("posts", recreate="never") as b:
        b.add_column(sa.Column("flickr_safety_level", sa.Integer(), nullable=True))
        b.add_column(sa.Column("flickr_safety_checked_at", sa.DateTime(), nullable=True))


def downgrade():
    with op.batch_alter_table("posts", recreate="never") as b:
        b.drop_column("flickr_safety_checked_at")
        b.drop_column("flickr_safety_level")
