"""Linux credential encryption; dedicated service-owned key, atomic files."""

def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

import json,os,secrets
from pathlib import Path
from cryptography.fernet import Fernet
KEY=Path(os.environ.get('HUYOU_VAULT_KEY',(_data_home() + '/school/vault.key')))
def cipher():
    return Fernet(KEY.read_bytes())
def save(path,value,*,key_path=None):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_name(path.name+'.'+secrets.token_hex(6)+'.tmp')
    box=cipher() if key_path is None else Fernet(Path(key_path).read_bytes())
    fd=os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,'wb') as f:f.write(box.encrypt(json.dumps(value).encode()))
    os.replace(tmp,path)
def load(path):return json.loads(cipher().decrypt(Path(path).read_bytes()))
