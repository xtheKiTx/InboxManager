"""One-off IMAP login probe. Usage:
    python test_login.py <imap_host> <email> <password>
Prints the server's real answer so we can tell an IP block from a bad password.
"""
import sys
import imaplib

host, email, pw = sys.argv[1], sys.argv[2], sys.argv[3]
print(f"host={host} email={email} pw_len={len(pw)}")
try:
    m = imaplib.IMAP4_SSL(host, 993)
    print("LOGIN:", m.login(email, pw))
    m.logout()
except Exception as e:
    print("ERROR:", repr(e))
