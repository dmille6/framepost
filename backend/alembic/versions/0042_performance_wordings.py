"""Give the seeded Performance template several wordings.

The template shipped with one description sentence, and a bulk apply stamped it on every
photo from a shoot — so the Instagram profile read as a mail merge: the same clause
order, the same punctuation, only the performer's name changing. Templates can now hold
alternates separated by a dashed line (see caption_text.split_variants); this upgrades
the seed to use them.

Only touches a template that still holds the original seeded sentence. One the
photographer has rewritten is theirs and is left exactly as written.

Revision ID: 0042_performance_wordings
Revises: 0041_ig_boosted
"""
from alembic import op
import sqlalchemy as sa

revision = "0042_performance_wordings"
down_revision = "0041_ig_boosted"
branch_labels = None
depends_on = None

ORIGINAL = '{performer} on stage during "{event}" at {venue}, {city}. {date}.'

# Every wording carries all five fields, so none can lose a fact the original stated,
# and the performer leads in most of them: the first line is all Instagram shows before
# "more", and the credit belongs there.
WORDINGS = "\n---\n".join([
    ORIGINAL,
    '{performer} performing in "{event}" - {date}\n{venue}, {city}',
    '{performer} at {venue}, {city}.\n"{event}", {date}.',
    '{performer}\n"{event}" · {venue}, {city} · {date}',
    '"{event}" at {venue}, {city}. {date}.\n{performer}',
    '{date}, {venue}, {city}. {performer} in "{event}".',
])

_UPDATE = sa.text(
    "UPDATE title_templates SET description_template = :new "
    "WHERE id = 'tpl_performance' AND description_template = :old"
)


def upgrade():
    op.get_bind().execute(_UPDATE, {"new": WORDINGS, "old": ORIGINAL})


def downgrade():
    op.get_bind().execute(_UPDATE, {"new": ORIGINAL, "old": WORDINGS})
