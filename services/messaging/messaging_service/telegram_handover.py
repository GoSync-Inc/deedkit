"""Private Telegram identity and prior-client handover used before opening a session."""
import json
import os
import re
import stat


def private_json(path):
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
    with os.fdopen(fd,'rb') as source:
        info=os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode&0o077 or info.st_size>65536:
            raise ValueError('private_config_permissions_or_size')
        return json.load(source)


def read_identity(account, credentials_file, permit_file):
    auth=private_json(credentials_file); permit=private_json(permit_file)
    if not isinstance(auth,dict) or set(auth)!={'api_id','api_hash','expected_user_id'}:
        raise ValueError('invalid_telegram_credentials')
    if type(auth['api_id']) is not int or auth['api_id']<=0 or type(auth['expected_user_id']) is not int or auth['expected_user_id']<=0:
        raise ValueError('invalid_telegram_identity')
    if not isinstance(auth['api_hash'],str) or not re.fullmatch(r'[a-fA-F0-9]{32}',auth['api_hash']):
        raise ValueError('invalid_telegram_credentials')
    if not isinstance(permit,dict) or permit.get('account')!=account or permit.get('expected_user_id')!=auth['expected_user_id'] or permit.get('prior_clients_stopped') is not True:
        raise RuntimeError('session_handover_not_confirmed')
    return auth
