"""booking integrity: no double booking, tenant-safe keys, idempotency, available_slots

Requires PostgreSQL 15+ (ON DELETE SET NULL with a column list).

Fails, without changing anything, if existing appointments already overlap or mix companies.

Revision ID: 011_booking_integrity
Revises: 010_reviews_misc
Create Date: 2026-12-29

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "011_booking_integrity"
down_revision: str | None = "010_reviews_misc"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# (column in appointments, referenced table, may be NULL)
TENANT_KEYS = (
    ("unit_id", "units", False),
    ("customer_id", "customers", False),
    ("service_id", "services", False),
    ("staff_profile_id", "staff_profiles", True),
    ("room_id", "rooms", True),
    ("coupon_id", "coupons", True),
)

AVAILABLE_SLOTS = """
-- Free slots of a service, in a unit, on one day (local date of the company).
--   p_staff_profile_id  NULL = any professional
--   p_ignore            appointment to disregard, used when rescheduling
--   p_now               for tests only
-- The unit, the professional and the service only show up if they are registered:
-- service_units, service_staff, business_hours and staff_working_hours are all required.
-- allow_online_booking / online_booking_enabled are NOT checked here, because the
-- admin panel uses this function too. Public channels must check them.
CREATE FUNCTION available_slots(
  p_company_id       uuid,
  p_unit_id          uuid,
  p_service_id       uuid,
  p_day              date,
  p_staff_profile_id uuid DEFAULT NULL,
  p_ignore           uuid DEFAULT NULL,
  p_now              timestamptz DEFAULT now()
) RETURNS TABLE (
  staff_profile_id uuid,
  staff_name       varchar,
  scheduled_start  timestamptz,
  scheduled_end    timestamptz,
  blocked_from     timestamptz,
  blocked_until    timestamptz,
  price            numeric
) LANGUAGE sql STABLE AS $$
  WITH offer AS (
    SELECT sp.id AS staff_id, u.full_name, c.timezone,
           cs.default_slot_interval_minutes AS step,
           cs.booking_min_notice_minutes    AS min_notice,
           cs.booking_max_days_ahead        AS max_days,
           make_interval(mins => coalesce(ss.custom_duration_minutes, s.duration_minutes))
             AS duration,
           make_interval(mins => s.buffer_before_minutes) AS buffer_before,
           make_interval(mins => s.buffer_after_minutes)  AS buffer_after,
           coalesce(ss.custom_price, s.price) AS price
    FROM companies c
    JOIN company_settings cs ON cs.company_id = c.id
    JOIN units un            ON un.company_id = c.id AND un.id = p_unit_id
                            AND un.status = 'active'
    JOIN services s          ON s.company_id = c.id AND s.id = p_service_id AND s.active
    JOIN service_units su    ON su.service_id = s.id AND su.unit_id = un.id AND su.active
    JOIN service_staff ss    ON ss.service_id = s.id AND ss.active
    JOIN staff_profiles sp   ON sp.id = ss.staff_profile_id AND sp.company_id = c.id
                            AND sp.is_bookable
                            AND (sp.unit_id IS NULL OR sp.unit_id = un.id)
    JOIN users u             ON u.id = sp.user_id
    WHERE c.id = p_company_id
      AND c.status = 'active'
      AND (p_staff_profile_id IS NULL OR sp.id = p_staff_profile_id)
  ), slot AS (
    SELECT DISTINCT o.*, t.local_start AT TIME ZONE o.timezone AS s_start
    FROM offer o
    JOIN staff_working_hours w ON w.staff_profile_id = o.staff_id
                              AND w.is_available
                              AND w.weekday = extract(dow FROM p_day)
    CROSS JOIN LATERAL generate_series(
      p_day + w.start_time,
      p_day + w.end_time - o.duration,      -- the service must fit in the shift
      make_interval(mins => o.step)
    ) AS t(local_start)
    WHERE EXISTS (                          -- and in the opening hours of the unit
      SELECT 1 FROM business_hours h
      WHERE h.unit_id = p_unit_id
        AND h.is_open
        AND h.weekday = extract(dow FROM p_day)
        AND p_day + h.start_time <= t.local_start
        AND p_day + h.end_time   >= t.local_start + o.duration)
  )
  SELECT s.staff_id, s.full_name, s.s_start, s.s_start + s.duration,
         s.s_start - s.buffer_before, s.s_start + s.duration + s.buffer_after, s.price
  FROM slot s
  WHERE s.s_start >= p_now + make_interval(mins => s.min_notice)
    AND s.s_start <  p_now + make_interval(days => s.max_days)
    AND NOT EXISTS (
      SELECT 1 FROM appointments a
      WHERE a.staff_profile_id = s.staff_id
        AND a.status NOT IN ('cancelled', 'rescheduled')
        AND a.id IS DISTINCT FROM p_ignore
        AND tstzrange(a.blocked_from, a.blocked_until)
            && tstzrange(s.s_start - s.buffer_before, s.s_start + s.duration + s.buffer_after))
    AND NOT EXISTS (
      SELECT 1 FROM staff_time_off f
      WHERE f.staff_profile_id = s.staff_id
        AND (f.unit_id IS NULL OR f.unit_id = p_unit_id)
        AND f.start_datetime < s.s_start + s.duration
        AND f.end_datetime   > s.s_start)
  ORDER BY s.s_start, s.full_name, s.staff_id
$$
"""


def upgrade() -> None:
    # 1. Tenant-safe keys: everything in an appointment belongs to the same company.
    for column, table, nullable in TENANT_KEYS:
        op.create_unique_constraint(f"uq_{table}_company_id_id", table, ["company_id", "id"])
        op.drop_constraint(f"appointments_{column}_fkey", "appointments", type_="foreignkey")
        op.create_foreign_key(
            f"fk_appointments_company_{column}",
            "appointments",
            table,
            ["company_id", column],
            ["company_id", "id"],
            # Without the column list, deleting the parent would also null company_id.
            ondelete=f"SET NULL ({column})" if nullable else "RESTRICT",
        )

    # 2. No double booking. The blocked range is the appointment plus the service buffers.
    op.execute("CREATE EXTENSION IF NOT EXISTS btree_gist")
    op.add_column("appointments", sa.Column("blocked_from", sa.DateTime(timezone=True)))
    op.add_column("appointments", sa.Column("blocked_until", sa.DateTime(timezone=True)))
    op.execute(
        "UPDATE appointments SET blocked_from = scheduled_start, blocked_until = scheduled_end"
    )
    op.alter_column("appointments", "blocked_from", nullable=False)
    op.alter_column("appointments", "blocked_until", nullable=False)
    op.create_check_constraint(
        "ck_appointments_time_order",
        "appointments",
        "blocked_from <= scheduled_start AND scheduled_start < scheduled_end"
        " AND scheduled_end <= blocked_until",
    )
    op.execute(
        """
        ALTER TABLE appointments ADD CONSTRAINT ex_appointments_no_double_booking
        EXCLUDE USING gist (
            staff_profile_id WITH =,
            tstzrange(blocked_from, blocked_until) WITH &&
        ) WHERE (status NOT IN ('cancelled', 'rescheduled'))
        """
    )

    # 3. Same key, same appointment: a retried request does not book twice.
    op.add_column("appointments", sa.Column("idempotency_key", sa.String(length=255)))
    op.create_unique_constraint(
        "uq_appointments_company_id_idempotency_key",
        "appointments",
        ["company_id", "idempotency_key"],
    )

    # 4. Free slots, calculated from hours, time off and appointments.
    for table in ("business_hours", "staff_working_hours"):
        op.execute(f"COMMENT ON COLUMN {table}.weekday IS '0 = Sunday ... 6 = Saturday'")
    op.execute(AVAILABLE_SLOTS)


def downgrade() -> None:
    op.execute("DROP FUNCTION available_slots(uuid, uuid, uuid, date, uuid, uuid, timestamptz)")
    for table in ("business_hours", "staff_working_hours"):
        op.execute(f"COMMENT ON COLUMN {table}.weekday IS NULL")
    op.drop_constraint("uq_appointments_company_id_idempotency_key", "appointments")
    op.drop_column("appointments", "idempotency_key")
    op.drop_constraint("ex_appointments_no_double_booking", "appointments")
    op.drop_constraint("ck_appointments_time_order", "appointments")
    op.drop_column("appointments", "blocked_until")
    op.drop_column("appointments", "blocked_from")
    # btree_gist stays: it may have been installed before this migration.
    for column, table, nullable in reversed(TENANT_KEYS):
        op.drop_constraint(f"fk_appointments_company_{column}", "appointments")
        op.create_foreign_key(
            f"appointments_{column}_fkey",
            "appointments",
            table,
            [column],
            ["id"],
            ondelete="SET NULL" if nullable else "RESTRICT",
        )
        op.drop_constraint(f"uq_{table}_company_id_id", table)
