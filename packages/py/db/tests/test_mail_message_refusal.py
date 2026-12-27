"""Which database errors mean "this mail cannot be stored" (#524). No database needed; the live
contract is ``test_mail_storable_pg.py``."""

from contextlib import asynccontextmanager

import pytest
from asyncpg.exceptions import DataError, InterfaceError
from sqlalchemy.exc import DBAPIError

from db.accessors import mail_message
from db.accessors.mail_message import UnstorableMessage, _refused_values


class _DriverError(Exception):
    def __init__(self, sqlstate=None, cause=None):
        super().__init__("driver message")
        self.sqlstate = sqlstate
        self.__cause__ = cause


def _error(sqlstate=None, cause=None):
    return DBAPIError("INSERT INTO mail_message", {}, _DriverError(sqlstate, cause))


@pytest.mark.parametrize(("sqlstate", "reason"), [
    ("22021", "22021"),  # a character outside the encoding
    ("22001", "22001"),  # a value too long for its column
    ("54000", "54000"),  # an index entry or a search vector above its maximum size
    ("54001", None),     # a statement too complex is not about the row
    ("23505", None), ("23502", None),              # constraint violations
    ("40001", None), ("40P01", None), ("55P03", None), ("57014", None),  # conflicts, locks, cancellation
    ("08006", None), (None, None),                 # connection errors
])
def test_only_a_refusal_of_the_rows_values_counts(sqlstate, reason):
    assert _refused_values(_error(sqlstate)) == reason


def test_a_value_the_driver_cannot_encode_counts():
    # asyncpg raises its own data exception before anything reaches the server. SQLAlchemy copies
    # that exception's state, the general one of class 22, to the error it raises in its place.
    refusal = DataError("invalid input for query argument")
    assert refusal.sqlstate == "22000"
    assert _refused_values(_error(refusal.sqlstate, cause=refusal)) == "22000"
    assert _refused_values(_error(cause=InterfaceError("connection is closed"))) is None


class _Session:
    """Just enough of a session: the flush inside the savepoint fails with the given error."""

    def __init__(self, error):
        self.error, self.in_savepoint, self.rolled_back, self.added = error, False, 0, []

    async def flush(self):
        if self.in_savepoint and self.error is not None:
            raise self.error

    @asynccontextmanager
    async def begin_nested(self):
        self.in_savepoint = True
        try:
            yield
        except BaseException:
            self.rolled_back += 1
            raise
        finally:
            self.in_savepoint = False

    async def execute(self, statement):
        class Result:
            @staticmethod
            def scalar_one_or_none():
                return None

        return Result()

    def add(self, row):
        self.added.append(row)


async def test_a_refused_row_raises_without_its_values_and_is_not_reported_as_created():
    session, created = _Session(_error("22021")), set()
    with pytest.raises(UnstorableMessage) as raised:
        await mail_message.upsert_message(account_id="a", folder="INBOX", provider_uid="1", subject="Hidden subject",
                                          session=session, created=created)
    assert raised.value.reason == "22021" and str(raised.value) == "22021"
    # The driver's error quotes the value it refused: it is not chained to what the caller logs.
    assert raised.value.__cause__ is None and raised.value.__suppress_context__
    assert session.rolled_back == 1 and created == set()


async def test_any_other_database_error_passes_through():
    session = _Session(_error("40001"))
    with pytest.raises(DBAPIError):
        await mail_message.upsert_message(account_id="a", folder="INBOX", provider_uid="1", session=session)
    assert session.rolled_back == 1


async def test_a_stored_row_is_returned_and_reported_as_created():
    session, created = _Session(None), set()
    row = await mail_message.upsert_message(account_id="a", folder="INBOX", provider_uid="1", subject="Subject",
                                            session=session, created=created)
    assert session.added == [row] and created == {row.id} and row.subject == "Subject"
