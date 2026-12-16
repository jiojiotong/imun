"""Install the SHA-256 digest of a one-use administrator bootstrap code."""
import re
import sys
import time
from .db import init_db, SessionLocal
from .ops import Operator


def main():
    init_db()
    value = sys.stdin.readline().strip()
    if not re.fullmatch('[a-f0-9]{64}', value):
        raise SystemExit('Supply a bootstrap code digest on stdin')
    with SessionLocal() as db:
        current=db.get(Operator,1)
        if current and current.password_hash:
            raise SystemExit('Already activated. The existing account was left unchanged.')
        if not current:
            current=Operator(id=1,password_hash='')
            db.add(current)
        current.activation_digest=value
        current.valid_until=int(time.time())+7*86400
        db.commit()
        print('Activation ready for seven days')


if __name__=='__main__':
    main()
