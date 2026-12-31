import logging
import os
from logging.handlers import SysLogHandler

handler = SysLogHandler
facility = SysLogHandler.LOG_LOCAL0

default_formatter = logging.Formatter(
    '%(asctime)s %(name)s: %(message)s',
    '%b %d %H:%M:%S',
)

# Only root can create /dev/log, so without it use hat-syslog-server
address = '/dev/log' if os.path.exists('/dev/log') else ('127.0.0.1', 6514)

default_handler = handler(
    address=address,
    facility=facility,
)
default_handler.setFormatter(default_formatter)
default_handler.setLevel(logging.DEBUG)

__all__ = ['default_formatter', 'default_handler', 'handler']
