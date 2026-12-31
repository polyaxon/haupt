from django.conf import settings


def pytest_configure():
    # The default hasher is slow on purpose, and most tests create a user
    settings.PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
