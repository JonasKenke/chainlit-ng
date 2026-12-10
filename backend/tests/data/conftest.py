import pytest

from chainlit.user import User


@pytest.fixture
def test_user() -> User:
    return User(identifier="test_user_identifier", metadata={})
