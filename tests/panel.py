"""A signed-in administrator, for tests of the control panel that aren't about signing in."""
from src.sso.sessions import EMERGENCY, Person

TOKEN = "t" * 43
ADMINISTRATOR = Person("admin", EMERGENCY, "", [], True, 2 ** 40)


def sign_in(client):
    client.cookies.set("sauron_session", TOKEN)
    return client
