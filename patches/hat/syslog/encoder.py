"""Syslog message encoder/decoder"""

import datetime
import re

from hat import json

from hat.syslog import common
from hat.syslog import older_formats


def msg_to_str(msg: common.Msg) -> str:
    """Create string representation of message according to RFC 5424"""
    pri = msg.facility.value * 8 + msg.severity.value

    version = msg.version
    if not 0 < version < 1000:
        raise ValueError('invalid version')

    timestamp = _timestamp_to_str(msg.timestamp)

    hostname = msg.hostname or '-'
    if len(hostname) > 255:
        raise ValueError('invalid hostname length')

    app_name = msg.app_name or '-'
    if len(app_name) > 48:
        raise ValueError('invalid app_name length')

    procid = msg.procid or '-'
    if len(procid) > 128:
        raise ValueError('invalid procid length')

    msgid = msg.msgid or '-'
    if len(msgid) > 32:
        raise ValueError('invalid msgid length')

    header = (f'<{pri}>{version} {timestamp} '
              f'{hostname} {app_name} {procid} {msgid}')

    if (not header.isascii() or
            not header.isprintable() or
            header.count(' ') != 5):
        raise ValueError('invalid header characters')

    data_msg = _data_msg_to_str(msg.data, msg.msg)

    return f'{header} {data_msg}'


def msg_from_str(msg_str: str) -> common.Msg:
    try:
        return _msg_from_rfc5424_str(msg_str)
    except ValueError:
        return older_formats.msg_from_rfc3164_str(msg_str)


def _msg_from_rfc5424_str(msg_str: str) -> common.Msg:
    """Parse message string formatted according to RFC 5424"""
    parts = msg_str.split(' ', 6)
    if len(parts) != 7:
        raise ValueError('invalid syslog message')

    pri_version, timestamp, hostname, app_name, procid, msgid, rest = parts

    header = msg_str[:len(msg_str) - len(rest) - 1]
    if not header.isascii() or not header.isprintable():
        raise ValueError('invalid header')

    match = _pri_version_pattern.fullmatch(pri_version)
    if not match:
        raise ValueError('invalid pri or version')

    pri = int(match[1])
    version = int(match[2])

    if pri > 191:
        raise ValueError('invalid pri')

    if not 0 < len(hostname) <= 255:
        raise ValueError('invalid hostname')

    if not 0 < len(app_name) <= 48:
        raise ValueError('invalid app_name')

    if not 0 < len(procid) <= 128:
        raise ValueError('invalid procid')

    if not 0 < len(msgid) <= 32:
        raise ValueError('invalid msgid')

    data, msg = _data_msg_from_str(rest)

    return common.Msg(facility=common.Facility(pri >> 3),
                      severity=common.Severity(pri & 7),
                      version=version,
                      timestamp=_timestamp_from_str(timestamp),
                      hostname=None if hostname == '-' else hostname,
                      app_name=None if app_name == '-' else app_name,
                      procid=None if procid == '-' else procid,
                      msgid=None if msgid == '-' else msgid,
                      data=data,
                      msg=msg)


def msg_to_json(msg: common.Msg) -> json.Data:
    """Convert message to json serializable data"""
    msg_json = {'facility': msg.facility.name,
                'severity': msg.severity.name,
                'version': msg.version}

    for key in ('timestamp', 'hostname', 'app_name', 'procid', 'msgid',
                'data', 'msg'):
        value = getattr(msg, key)
        if value is not None:
            msg_json[key] = value

    return msg_json


def msg_from_json(msg: json.Data) -> common.Msg:
    """Convert json serializable data to message"""
    version = msg['version']
    if not isinstance(version, int) or isinstance(version, bool):
        raise ValueError('invalid version')

    if 'timestamp' in msg:
        timestamp = msg['timestamp']
        if not isinstance(timestamp, (int, float)) or isinstance(timestamp,
                                                                 bool):
            raise ValueError('invalid timestamp')

    for key in ('hostname', 'app_name', 'procid', 'msgid', 'msg'):
        if key in msg and not isinstance(msg[key], str):
            raise ValueError(f'invalid {key}')

    if 'data' in msg:
        data = msg['data']
        if not isinstance(data, dict):
            raise ValueError('invalid structured data')

        for params in data.values():
            if not isinstance(params, dict):
                raise ValueError('invalid structured data')

            for value in params.values():
                if not isinstance(value, str):
                    raise ValueError('invalid structured data')

    return common.Msg(facility=common.Facility[msg['facility']],
                      severity=common.Severity[msg['severity']],
                      version=version,
                      timestamp=msg.get('timestamp'),
                      hostname=msg.get('hostname'),
                      app_name=msg.get('app_name'),
                      procid=msg.get('procid'),
                      msgid=msg.get('msgid'),
                      data=msg.get('data'),
                      msg=msg.get('msg'))


_pri_version_pattern = re.compile(r'<(\d{1,3})>([1-9]\d{0,2})', re.ASCII)

_timestamp_pattern = re.compile(r'(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})'
                                r'(?:\.(\d+))?'
                                r'(Z|[+-]\d{2}:\d{2})', re.ASCII)

_sd_name = r'[\x21\x23-\x3c\x3e-\x5c\x5e-\x7e]{1,32}'

_param_value = r'[^"\\\]]*(?:\\.[^"\\\]]*)*'

_sd_name_pattern = re.compile(_sd_name)

_sd_param_pattern = re.compile(rf' ({_sd_name})="({_param_value})"',
                               re.DOTALL)


def _timestamp_to_str(timestamp: common.Timestamp | None) -> str:
    if timestamp is None:
        return '-'

    return datetime.datetime.fromtimestamp(
        timestamp, datetime.timezone.utc).replace(
        tzinfo=None).isoformat() + 'Z'


def _timestamp_from_str(timestamp_str: str) -> common.Timestamp | None:
    if timestamp_str == '-':
        return

    match = _timestamp_pattern.fullmatch(timestamp_str)
    if not match:
        raise ValueError('invalid timestamp')

    date_time, fraction, tz = match.groups()

    fraction = (fraction or '')[:6].ljust(6, '0')
    if tz == 'Z':
        tz = '+00:00'

    return datetime.datetime.fromisoformat(
        f'{date_time}.{fraction}{tz}').timestamp()


def _data_msg_to_str(data: common.Data | None,
                     msg: str | None
                     ) -> str:
    if data:
        buff = []
        for sd_id, params in data.items():
            if not _sd_name_pattern.fullmatch(sd_id):
                raise ValueError('invalid data id')

            buff.append(f'[{sd_id}')

            for name, value in params.items():
                if not _sd_name_pattern.fullmatch(name):
                    raise ValueError('invalid data param name')

                if '\\' in value:
                    value = value.replace('\\', '\\\\')

                if '"' in value:
                    value = value.replace('"', '\\"')

                if ']' in value:
                    value = value.replace(']', '\\]')

                buff.append(f' {name}="{value}"')

            buff.append(']')

        data_str = ''.join(buff)

    else:
        data_str = '-'

    if msg:
        return f'{data_str} \ufeff{msg}'

    return data_str


def _data_msg_from_str(data_msg_str: str
                       ) -> tuple[common.Data | None, str | None]:
    if data_msg_str[:1] == '-':
        data = None
        pos = 1

    else:
        data = {}
        pos = 0

        while data_msg_str.startswith('[', pos):
            match = _sd_name_pattern.match(data_msg_str, pos + 1)
            if not match:
                raise ValueError('invalid data id')

            sd_id = match.group()
            if sd_id in data:
                raise ValueError('duplicate data id')

            pos = match.end()
            params = {}

            while True:
                match = _sd_param_pattern.match(data_msg_str, pos)
                if not match:
                    break

                name, value = match.groups()
                params[name] = _unescape_value(value)
                pos = match.end()

            if not data_msg_str.startswith(']', pos):
                if data_msg_str.startswith(' ', pos):
                    raise ValueError('invalid data param')

                raise ValueError('invalid data element')

            data[sd_id] = params
            pos += 1

        if not data:
            raise ValueError('invalid data')

    if pos == len(data_msg_str):
        return data, None

    if not data_msg_str.startswith(' ', pos):
        raise ValueError('invalid syslog message')

    if data_msg_str.startswith('\ufeff', pos + 1):
        return data, data_msg_str[pos + 2:]

    return data, data_msg_str[pos + 1:]


def _unescape_value(value: str) -> str:
    if '\\' not in value:
        return value

    if '\\\\' not in value:
        return value.replace('\\"', '"').replace('\\]', ']')

    return '\\'.join([i.replace('\\"', '"').replace('\\]', ']')
                      for i in value.split('\\\\')])
