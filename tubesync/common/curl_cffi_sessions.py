from functools import partial
from curl_cffi import Session


ChromeSession = partial(Session, impersonate='chrome152')
