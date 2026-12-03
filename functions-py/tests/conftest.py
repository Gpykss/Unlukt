"""pytest setup: make `import unlukt` work and give each test a fresh fake database."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.fake_firestore import FakeDb  # noqa: E402


@pytest.fixture
def db():
    return FakeDb()
