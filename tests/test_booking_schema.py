from types import SimpleNamespace
from uuid import uuid4

import psycopg
import pytest
from psycopg import errors

DAY = "2027-01-05"  # a Tuesday
NOW = "2027-01-04 08:00-03"


def insert(db, table, **values):
    columns = ", ".join(values)
    marks = ", ".join(["%s"] * len(values))
    query = f"INSERT INTO {table} ({columns}) VALUES ({marks}) RETURNING id"
    return db.execute(query, list(values.values())).fetchone()[0]


def make_shop(db):
    """One professional, Tuesday 9h-12h, 30 min service with a 10 min buffer after it."""
    s = SimpleNamespace()
    s.company = insert(db, "companies", legal_name="Barbearia")
    insert(db, "company_settings", company_id=s.company)
    s.unit = insert(db, "units", company_id=s.company, name="Centro")
    email = f"{uuid4().hex}@example.com"
    user = insert(db, "users", company_id=s.company, full_name="Leo", email=email, role="staff")
    s.staff = insert(db, "staff_profiles", company_id=s.company, user_id=user)
    s.customer = insert(db, "customers", company_id=s.company, full_name="Caio")
    s.service = insert(
        db,
        "services",
        company_id=s.company,
        name="Corte",
        duration_minutes=30,
        buffer_after_minutes=10,
        price=50,
    )
    insert(db, "service_units", service_id=s.service, unit_id=s.unit)
    insert(db, "service_staff", service_id=s.service, staff_profile_id=s.staff, custom_price=60)
    hours = {"weekday": 2, "end_time": "12:00"}
    insert(db, "business_hours", unit_id=s.unit, start_time="08:00", **hours)
    insert(db, "staff_working_hours", staff_profile_id=s.staff, start_time="09:00", **hours)
    return s


@pytest.fixture
def shop(db):
    return make_shop(db)


def book(db, shop, start="10:00", end="10:30", until="10:40", **overrides):
    values = {
        "company_id": shop.company,
        "unit_id": shop.unit,
        "customer_id": shop.customer,
        "staff_profile_id": shop.staff,
        "service_id": shop.service,
        "status": "confirmed",
        "scheduled_start": f"{DAY} {start}-03",
        "scheduled_end": f"{DAY} {end}-03",
        "blocked_from": f"{DAY} {start}-03",
        "blocked_until": f"{DAY} {until}-03",
        "listed_price": 60,
        "final_price": 60,
    }
    return insert(db, "appointments", **(values | overrides))


def slots(db, shop, ignore=None, company=None):
    rows = db.execute(
        "SELECT to_char(scheduled_start AT TIME ZONE 'America/Sao_Paulo', 'HH24:MI')"
        " FROM available_slots(%s, %s, %s, %s, NULL, %s, %s)",
        [company or shop.company, shop.unit, shop.service, DAY, ignore, NOW],
    )
    return [row[0] for row in rows]


def test_overlap_is_rejected_including_buffer(db, shop):
    book(db, shop)
    with pytest.raises(errors.ExclusionViolation), db.transaction():
        book(db, shop)
    with pytest.raises(errors.ExclusionViolation), db.transaction():
        book(db, shop, "10:30", "11:00", "11:10")
    book(db, shop, "10:40", "11:10", "11:20")


@pytest.mark.parametrize("status", ["cancelled", "rescheduled"])
def test_released_appointment_frees_the_time(db, shop, status):
    first = book(db, shop)
    db.execute("UPDATE appointments SET status = %s WHERE id = %s", [status, first])
    assert "10:00" in slots(db, shop)
    book(db, shop)


def test_concurrent_bookings_only_one_wins(database):
    with psycopg.connect(database) as first, psycopg.connect(database) as second:
        shop = make_shop(first)
        first.commit()
        try:
            book(first, shop)
            second.execute("SET lock_timeout = '300ms'")
            # The second one waits for the first instead of booking the same time.
            with pytest.raises(errors.LockNotAvailable):
                book(second, shop)
            second.rollback()
            first.commit()
            with pytest.raises(errors.ExclusionViolation):
                book(second, shop)
        finally:
            first.rollback()
            second.rollback()


@pytest.mark.parametrize("key", ["unit", "customer", "staff", "service"])
def test_appointment_cannot_mix_companies(db, shop, key):
    other = make_shop(db)
    column = "staff_profile_id" if key == "staff" else f"{key}_id"
    with pytest.raises(errors.ForeignKeyViolation), db.transaction():
        book(db, shop, **{column: getattr(other, key)})


def test_deleting_staff_keeps_the_appointment(db, shop):
    appointment = book(db, shop)
    db.execute("DELETE FROM staff_profiles WHERE id = %s", [shop.staff])
    row = db.execute(
        "SELECT company_id, staff_profile_id FROM appointments WHERE id = %s", [appointment]
    ).fetchone()
    assert row == (shop.company, None)


def test_idempotency_key_is_unique_per_company(db, shop):
    book(db, shop, idempotency_key="abc")
    with pytest.raises(errors.UniqueViolation), db.transaction():
        book(db, shop, "11:00", "11:30", "11:40", idempotency_key="abc")
    book(db, make_shop(db), idempotency_key="abc")


def test_slots_respect_shift_and_bookings(db, shop):
    assert slots(db, shop) == ["09:00", "09:30", "10:00", "10:30", "11:00", "11:30"]
    appointment = book(db, shop)
    # 09:30 is gone too: its buffer would run into the 10:00 appointment.
    assert slots(db, shop) == ["09:00", "11:00", "11:30"]
    assert "10:00" in slots(db, shop, ignore=appointment)


def test_slots_respect_time_off_opening_hours_and_company(db, shop):
    insert(
        db,
        "staff_time_off",
        staff_profile_id=shop.staff,
        start_datetime=f"{DAY} 09:00-03",
        end_datetime=f"{DAY} 10:00-03",
    )
    db.execute("UPDATE business_hours SET end_time = '11:00' WHERE unit_id = %s", [shop.unit])
    assert slots(db, shop) == ["10:00", "10:30"]
    assert slots(db, shop, company=make_shop(db).company) == []
    db.execute("UPDATE companies SET status = 'blocked' WHERE id = %s", [shop.company])
    assert slots(db, shop) == []


def test_slots_use_custom_price_and_return_a_bookable_row(db, shop):
    slot = db.execute(
        "SELECT staff_profile_id, scheduled_start, scheduled_end, blocked_from, blocked_until,"
        " price FROM available_slots(%s, %s, %s, %s, %s, NULL, %s)",
        [shop.company, shop.unit, shop.service, DAY, shop.staff, NOW],
    ).fetchone()
    assert slot[5] == 60
    names = (
        "staff_profile_id",
        "scheduled_start",
        "scheduled_end",
        "blocked_from",
        "blocked_until",
    )
    book(db, shop, **dict(zip(names, slot[:5], strict=True)))
    assert "09:00" not in slots(db, shop)
